# Setting up an Orange Pi cluster

From nothing to six boards that run jobs, using any computer that can reach the boards with SSH.
The Windows setup isn't needed for this, and the cluster never connects to it: both only talk to
GitHub. Set up **one board completely first**, let it run a few jobs, then add the others.

Below, `opi1` is the main board, with the dispatcher and the dashboard. Replace the names, the
user `pi` and the addresses with yours.

**Update the Windows dispatcher to this version first**, if both should serve the same repos. An
older one has no `CLAIM_DELAY_SECONDS`, and ignores jobs with a job type label.

## 1. Every board: Docker and disk

1. Give the board a fixed address (a DHCP reservation in the router) and its own hostname.
2. Install Docker Engine with the Compose plugin
   ([Debian](https://docs.docker.com/engine/install/debian/),
   [Ubuntu](https://docs.docker.com/engine/install/ubuntu/)), and git. Let your user run Docker,
   then log out and in again:

   ```
   sudo usermod -aG docker $USER
   ```

3. Check that this prints `aarch64`, and no `No memory limit support` warning:

   ```
   docker info | grep -E 'Architecture|WARNING'
   ```

4. Get this repository, in the same folder on every board:

   ```
   git clone https://github.com/rakhitha-karunarathne/my-docker-github-runner.git ~/local-runner
   cd ~/local-runner
   ```

5. The boards boot from the SSD that Docker also uses, so give Docker a fixed part of it. Do it
   now, while Docker is still empty. For 800 GB of 1 TB:

   ```
   sudo bash scripts/limit-docker-disk.sh 800
   ```

   It explains what it changes. It hasn't been tried on a real board yet, so begin with the
   first one, and check afterwards that Docker works: `docker run --rm hello-world`.

## 2. The main board

1. Copy the example and set `AGENT_PUBLISH` to this board's address:

   ```
   cp examples/env/linux-arm64-cluster.env .env
   nano .env
   ```

   `RUNNER_NAME_PREFIX` must differ from every other dispatcher's (`opi` here, `ldr` on Windows).
2. Add a GitHub token per owner, as in the [README](../README.md#1-create-the-access-tokens-one-per-owner).
   Make new ones rather than reusing those of the Windows setup:

   ```
   mkdir -p secrets/tokens
   nano secrets/tokens/<owner>.txt
   chmod 600 secrets/tokens/*.txt
   ```

   Tokens go **only on this board**, never on the others, and never into Git. They are plain text,
   and jobs that run on this board could read them. See
   [Keep tokens and keys safe](../README.md#keep-tokens-and-keys-safe). With five other boards for the
   jobs, you can later set this one's max runners to 0 to rule that out.

3. Deploy. The board builds all images itself, for ARM64, so the first time takes a while:

   ```
   bash deploy.sh
   ```

4. Open the dashboard from your computer at the address `deploy.sh` printed, such as
   `http://192.168.1.31:8080`. Sign in with `admin` / `admin` and choose your own password
   right away: it is plain HTTP, and until then anyone on the network can take the account.
   To keep other computers out afterwards, switch that off in **settings**, and open it
   through SSH instead, at `http://localhost:8081`:

   ```
   ssh -L 8081:localhost:8080 pi@opi1
   ```

   If something else on the board already uses port 8080 (Dozzle does), set `DASHBOARD_PORT`,
   for example to `8090`.

5. Check in the dashboard that **Docker hosts** shows `opi1` online, and that **images** lists
   `frontend` and `backend`. `docker compose logs proxy` should contain `gateway: on`.
6. Run a workflow with `runs-on: [self-hosted, local-docker, arm64]`, which can only run here. Try
   [examples/local-docker-test.yml](../examples/local-docker-test.yml) with that label first, then
   real jobs, before adding the other boards. Before a repo's normal jobs come here, see "Before
   ARM64 machines serve a repo" in
   [multi-machine-setup.md](multi-machine-setup.md#5-several-dispatchers-for-the-same-repos).

As soon as this board is online, it takes **every** queued job labelled `[self-hosted,
local-docker]` of the owners with a token here. To keep it to your test at first, limit the token
to one test repo, or click **pause new jobs** when you don't want any.

Android jobs can't run here. Before a repo with Android jobs is served by this board, those jobs need
`x64` in `runs-on`, or `android` once the Windows side has that image. Otherwise they may start here
and fail.

## 3. The other boards

For each one, after section 1:

1. In the dashboard: **Docker hosts** > **add host**, with an id such as `opi2` and 2 runners. The
   dialog shows a key, a certificate and lines for `.env`. The key is shown only once.
2. On the board, save them. The key is a secret: copy it over SSH, not through a chat or Git.

   ```
   mkdir -p secrets/agent
   nano secrets/agent/agent.key
   nano secrets/agent/dispatcher.crt
   chmod 600 secrets/agent/agent.key
   ```

3. Create `.env` from the lines in the dialog, plus the "All boards" part of
   [the example](../examples/env/linux-arm64-cluster.env):

   ```
   COMPOSE_PROFILES=agent
   HOST_NAME=opi2
   DISPATCHER_URL=https://192.168.1.31:8443
   RUNNER_LABELS=self-hosted,linux,arm64,local-docker
   RUNNER_NAME_PREFIX=opi
   CACHE_VOLUME_PREFIX=opi
   INSTALL_ANDROID=auto
   RUNNER_IMAGES=frontend,backend
   PROXY_CACHE_MB=204800
   CLEANUP_KEEP_HOURS=168
   ```

4. Run `bash deploy.sh`. The board then shows as online in the dashboard.

Jobs spread over the boards by load. A repo's first job on each board is slower, because its
caches fill.

## 4. Later

- **Updating:** pause new jobs, wait for the running ones, then on the main board run
  `git pull`, `bash deploy.sh` and `bash scripts/update-hosts.sh opi2 opi3 opi4 opi5 opi6`. The
  last one needs SSH access from the main board to the others with a key. To update without
  stopping jobs, restart only what changed, and the agents when idle: see
  [Updating](multi-machine-setup.md#3-updating).
- **The boards also run a Docker Swarm?** The runner system runs next to it with plain
  `docker compose`. Swarm services that publish a port in host mode (Dozzle: 8080) take that
  port on every board, so move the dashboard with `DASHBOARD_PORT`. On manager boards, change
  Docker (such as `limit-docker-disk.sh`) one board at a time, so the swarm keeps its quorum.
- **Another runner image:** see [Runner images](../README.md#runner-images). Add it to
  `RUNNER_IMAGES` on every board that should run those jobs.
- **Problems:** see Troubleshooting in [multi-machine-setup.md](multi-machine-setup.md#7-troubleshooting).
