# stackfetch

`stackfetch` is a lightweight CD tool ("GitOps Lite") for single-host Docker Compose setups. When you push changes to git, it pulls them into your existing checkout and rebuilds and redeploys only the stacks that changed.

Unlike full GitOps tools that keep their own mirror and continuously overwrite manual changes, `stackfetch` leaves ownership of the checkout and stacks with you. You can still SSH in, edit files, stop a container, or run `docker compose` directly in the same folder without `stackfetch` fighting you.

## Behavior

- Fails the sync cycle (and pings `<url>/fail` if configured) if the working tree has uncommitted changes, is on the wrong branch or detached `HEAD`, is ahead of `origin/<branch>`, or has diverged.
- Fast-forwards `origin/<branch>` and diffs changed top-level directories, skipping `STACKFETCH_SKIP_DIRS` and directories without a Compose file.
- Builds images before recreating containers so a failed build leaves running containers untouched.
- Leaves stopped containers stopped (`up --no-start --no-deps` for non-running services, `up -d --no-deps --wait` for running services so healthchecks pass before moving on).
- Orders services using `network_mode: service:<target>` after their target and force-recreates them if the target container is recreated or their attached container ID is stale.
- Persists unresolved deployment failures in `/data/state.json`. Subsequent ticks keep reporting them on `<url>/fail` without rebuilding in a loop. A later commit touching a failed stack clears it if it succeeds (or is removed or skipped).
- On startup, retries persisted failed stacks once on the first cron tick where git sync succeeds.
- Runs sync and prune jobs sequentially in a single thread. Missed ticks during a long build are skipped instead of running back-to-back.
- Prunes unused images (`docker image prune`) and dangling build cache (`docker buildx prune`) without deleting stopped containers or volumes.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `STACKFETCH_REPO_DIR` | required | Path to the mounted git checkout (must match the host path) |
| `STACKFETCH_BRANCH` | `main` | Branch to poll and fast-forward |
| `STACKFETCH_REMOTE` | `origin` | Git remote name |
| `STACKFETCH_SYNC_CRON` | `*/2 * * * *` | Cron expression for git sync and deploy runs (`cronsim`, Debian cron semantics) |
| `STACKFETCH_SKIP_DIRS` | empty | Comma-separated top-level directories to skip |
| `STACKFETCH_PRUNE_CRON` | `0 4 * * *` | Cron expression for image and build-cache pruning (empty disables pruning) |
| `STACKFETCH_PRUNE_ALL_IMAGES` | `true` | Remove all unused images, including tagged ones |
| `STACKFETCH_WAIT_TIMEOUT_SECONDS` | `120` | Seconds to wait for running services to become healthy (or running if no healthcheck is defined) via `docker compose up --wait`; `0` disables waiting |
| `STACKFETCH_HEALTHCHECKS_IO_SYNC_URL` | unset | Optional Healthchecks.io ping URL for sync jobs |
| `STACKFETCH_HEALTHCHECKS_IO_PRUNE_URL` | unset | Optional Healthchecks.io ping URL for prune jobs |
| `STACKFETCH_LOG_LEVEL` | `INFO` | Python log level |
| `TZ` | `UTC` | IANA timezone used to evaluate cron schedules (for example `Europe/Berlin`) |

### Healthchecks.io

When a ping URL is set, `stackfetch` sends HTTP `POST` requests to:

- `<url>/start` when the job begins
- `<url>` when the job finishes with no unresolved errors
- `<url>/fail` with the error message and captured git or Docker output in the body (tail-truncated to 100 KB so the final error survives)

Ping errors are logged as warnings and do not stop the scheduler. Configure the same cron expression and timezone in Healthchecks.io so missed runs trigger alerts.

### Docker Connection

Because `stackfetch` invokes the `docker` CLI through `python-on-whales`, standard Docker environment variables control daemon access:

| Variable | Description |
| --- | --- |
| `DOCKER_HOST` | Daemon endpoint such as `unix:///var/run/docker.sock`, `tcp://docker-proxy:2375`, or `ssh://user@host` |
| `DOCKER_CONTEXT` | Name of a configured Docker context |
| `DOCKER_TLS_VERIFY` | Enable TLS verification for `tcp://` connections |
| `DOCKER_CERT_PATH` | Directory containing TLS client certificates |

When using a socket proxy, allow `POST`, `CONTAINERS`, `IMAGES`, `NETWORKS`, `VOLUMES`, `BUILD`, and `INFO` so builds, container updates, and pruning work.

## Requirements

### Matching Repo Mount Path

Mount the git checkout at the exact same path on the host and inside the container (for example `/home/user/docker:/home/user/docker`) and set `STACKFETCH_REPO_DIR` to that path. Relative bind mounts in stack Compose files (such as `./redis.conf:/redis.conf:ro`) are resolved by the Docker daemon on the host using the path passed by `docker compose`. If the paths differ, the daemon looks for a missing host path.

### User and Groups

Set `user` to the UID and GID that own the git checkout on the host, and add the host `docker` group GID via `group_add`:

```sh
id -u && id -g
stat -c '%g' /var/run/docker.sock
```

- Matching UID/GID keeps `git merge --ff-only` from creating root-owned files in your working tree.
- Adding the `docker` group GID grants socket access without running as root. Running as root works without `group_add`, but breaks file ownership in the checkout.
- The image defines a `/etc/passwd` entry for UID/GID `1000:1000` because OpenSSH refuses to run for an unknown UID. For any other UID, mount `/etc/passwd:/etc/passwd:ro`.

### SSH Authentication

For unattended polling over SSH, use a dedicated passphrase-free read-only deploy key scoped to the target repository.

OpenSSH cannot prompt for a passphrase inside the container. If you have to use an encrypted key, forward a host `ssh-agent` socket:

```yaml
environment:
  SSH_AUTH_SOCK: /run/ssh-agent.sock
  GIT_SSH_COMMAND: ssh -o UserKnownHostsFile=/tmp/known_hosts -o StrictHostKeyChecking=accept-new
volumes:
  - ${SSH_AUTH_SOCK}:/run/ssh-agent.sock:ro
```

Agent forwarding only works while the host agent stays unlocked, and any process with access to the socket can sign with every loaded key. A dedicated unencrypted read-only deploy key avoids both problems.

## Manual Recovery

Because `stackfetch` tracks failures in `/data/state.json` and does not inspect manual `docker compose up` calls:

- Fix in git and push: the next sync tick pulls the commit, redeploys the stack, clears `/data/state.json`, and pings success.
- Edit locally without committing: the working tree is dirty, so sync fails and reports `git status --porcelain` until you commit and push or revert.
- Fix an external issue (such as registry outage or host permissions) without changing git: restart the `stackfetch` container to trigger its one-time startup retry against `/data/state.json`.

## Limitations

- Exclude the directory containing `stackfetch` itself in `STACKFETCH_SKIP_DIRS`. Recreating its own container will interrupt the sync cycle mid-deploy. Changes to `stackfetch` itself need to be updated manually.
- New stack directories added in git are built and created with `up --no-start --no-deps`, but not started automatically. Run `docker compose up -d` once manually when adding a new stack.
- Deleted stack directories are skipped; `stackfetch` does not run `docker compose down`.
- Changes to root-level files (outside a subdirectory) are ignored.
- Floating image tags (such as `:latest`) are not pulled automatically unless the stack directory changes in git.
- Manual edits or `docker compose up` drift are not reconciled automatically on restart.

## Security

`stackfetch` needs access to the Docker daemon socket (or a socket proxy with container, image, network, volume, and build permissions), which is effectively root-equivalent on the host. Pin image tags or digests if you want tighter control over updates.

## Example `compose.yml`

```yaml
volumes:
  data:

services:
  stackfetch:
    image: ghcr.io/wasdennnoch/stackfetch:latest
    restart: unless-stopped
    user: "1000:1000"
    group_add:
      - "999" # output of: stat -c '%g' /var/run/docker.sock
    environment:
      TZ: Europe/Berlin
      STACKFETCH_REPO_DIR: /home/user/docker
      STACKFETCH_BRANCH: main
      STACKFETCH_SKIP_DIRS: docs,stackfetch
      STACKFETCH_SYNC_CRON: "*/5 * * * *"
      STACKFETCH_PRUNE_CRON: "0 4 * * *"
      # STACKFETCH_HEALTHCHECKS_IO_SYNC_URL: https://hc-ping.com/<sync-uuid>
      # STACKFETCH_HEALTHCHECKS_IO_PRUNE_URL: https://hc-ping.com/<prune-uuid>
      GIT_SSH_COMMAND: ssh -i /run/secrets/ssh_key -o IdentitiesOnly=yes -o UserKnownHostsFile=/tmp/known_hosts -o StrictHostKeyChecking=accept-new
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      - /home/user/docker:/home/user/docker
      - /opt/stackfetch/deploy_key:/run/secrets/ssh_key:ro
      - data:/data
```

Exclude the directory containing `stackfetch` itself in `STACKFETCH_SKIP_DIRS`. Mount a persistent volume at `/data` so unresolved deployment failures survive restarts (the image creates `/data` owned by `1000:1000`).

## Development

Requires Python 3.14+ and `uv`:

```sh
uv sync
uv run ty check
uv run ruff check .
uv run ruff format --check .
uv run pytest --cov=app --cov-report=term-missing
```
