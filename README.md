# stackfetch

Polls an existing git checkout in place, builds and updates changed Docker Compose stacks, and periodically prunes unused images and build cache.

## Behavior

- Fails the sync cycle (and pings `<url>/fail` if configured) if the working tree has uncommitted changes, is on the wrong branch or detached `HEAD`, is ahead of `origin/<branch>`, or has diverged.
- Fast-forwards `origin/<branch>` and persists unresolved stack deployment failures to `/data/state.json`. Subsequent ticks keep reporting them on `<url>/fail` without rebuilding in a loop; a later commit touching that stack clears it if it succeeds (or is removed/skipped), and restarting `stackfetch` retries persisted failed stacks once on the first cron tick.
- Diffs changed top-level directories, skips `STACKFETCH_SKIP_DIRS` and directories without a Compose file.
- Builds images before recreating containers so a failed build leaves running containers untouched.
- Keeps stopped containers stopped (`up --no-start --no-deps` for non-running services, `up -d --no-deps` for running ones).
- Prunes unused images (`docker image prune`) and dangling build cache (`docker buildx prune`) without removing stopped containers or volumes.

## Configuration

| Variable | Default | Description |
| --- | --- | --- |
| `STACKFETCH_REPO_DIR` | required | Path to the mounted git checkout (must match the host path) |
| `STACKFETCH_BRANCH` | `master` | Branch to poll and fast-forward |
| `STACKFETCH_REMOTE` | `origin` | Git remote name |
| `STACKFETCH_SYNC_CRON` | `*/2 * * * *` | Cron expression for git sync and deploy runs (uses Debian cron semantics via `cronsim`) |
| `STACKFETCH_SKIP_DIRS` | empty | Comma-separated top-level directories to skip |
| `STACKFETCH_PRUNE_CRON` | `0 4 * * *` | Cron expression for image/build-cache pruning (empty disables pruning) |
| `STACKFETCH_PRUNE_ALL_IMAGES` | `true` | Remove all unused images, not just dangling ones |
| `STACKFETCH_HEALTHCHECKS_IO_SYNC_URL` | unset | Optional Healthchecks.io ping URL for sync jobs |
| `STACKFETCH_HEALTHCHECKS_IO_PRUNE_URL` | unset | Optional Healthchecks.io ping URL for prune jobs |
| `STACKFETCH_LOG_LEVEL` | `INFO` | Python log level |
| `TZ` | `UTC` | IANA timezone used to evaluate cron schedules (for example `Europe/Berlin`) |

### Healthchecks.io

When a ping URL is set, `stackfetch` sends HTTP `POST` requests to:

- `<url>/start` when the job begins
- `<url>` when the job finishes without errors
- `<url>/fail` with the error message and captured git or Docker command output in the request body when the job fails (keeping the last 100 KB if truncated so the final error stays intact)

Ping errors are logged as warnings and do not stop the scheduler.

Set the matching cron expression and timezone in Healthchecks.io so missed runs trigger alerts.

### Docker Connection

Because `stackfetch` calls the `docker` CLI via `python-on-whales`, standard Docker environment variables control how it connects to the daemon:

| Variable | Description |
| --- | --- |
| `DOCKER_HOST` | Daemon endpoint: `unix:///var/run/docker.sock`, `tcp://docker-proxy:2375`, or `ssh://user@host` |
| `DOCKER_CONTEXT` | Name of a configured Docker context |
| `DOCKER_TLS_VERIFY` | Enable TLS verification for `tcp://` connections |
| `DOCKER_CERT_PATH` | Directory containing TLS client certificates |

If pointing `DOCKER_HOST` at a socket proxy, allow `POST`, `CONTAINERS`, `IMAGES`, `NETWORKS`, `VOLUMES`, `BUILD`, and `INFO` so builds, container updates, and pruning work.

## Requirements

### Matching Repo Mount Path

Mount the git checkout at the exact same path on the host and inside the container (for example `/home/user/docker:/home/user/docker`) and set `STACKFETCH_REPO_DIR` to that path. Relative bind mounts in stack Compose files (such as `./redis.conf:/redis.conf:ro`) are resolved by the Docker daemon on the host using the path passed by `docker compose`. If the paths differ, the daemon looks for a path that does not exist on the host.

### User and Groups

Set `user` to the UID and GID that own the git checkout on the host, and add the host `docker` group GID with `group_add`:

```sh
id -u && id -g
stat -c '%g' /var/run/docker.sock
```

- The matching UID/GID keeps `git merge --ff-only` from leaving root-owned files in your working tree.
- The `docker` group GID grants access to `/var/run/docker.sock` without running as root. Running as root works without `group_add`, but it is not recommended and breaks file ownership in the mounted repo.
- The image includes a `/etc/passwd` entry for UID/GID `1000:1000` because OpenSSH refuses to run for an unknown UID. If your host user has a different UID, also mount `/etc/passwd:/etc/passwd:ro`.

### SSH Authentication

For unattended cloning over SSH, prefer a dedicated, passphrase-free read-only deploy key scoped to the target repository.

OpenSSH cannot prompt for a passphrase inside the container. If you must use a passphrase-protected key:

- Forward a host `ssh-agent` into the container (unlock the key once on the host):
  ```yaml
  environment:
    SSH_AUTH_SOCK: /run/ssh-agent.sock
    GIT_SSH_COMMAND: ssh -o UserKnownHostsFile=/tmp/known_hosts -o StrictHostKeyChecking=accept-new
  volumes:
    - ${SSH_AUTH_SOCK}:/run/ssh-agent.sock:ro
  ```
- Note that the agent socket only lasts until the host agent stops or locks, and any process with access to it can sign with every loaded key. A dedicated unencrypted read-only deploy key avoids both problems.

## Example `compose.yml`

```yaml
volumes:
  data:

services:
  stackfetch:
    image: git.lan.unicorn.vet/packages/stackfetch:latest
    restart: unless-stopped
    user: "1000:1000"
    group_add:
      - "999" # output of: stat -c '%g' /var/run/docker.sock
    environment:
      TZ: Europe/Berlin
      STACKFETCH_REPO_DIR: /home/user/docker
      STACKFETCH_SKIP_DIRS: adguard,adguard-sync,stackfetch
      STACKFETCH_SYNC_CRON: "*/2 * * * *"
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

Exclude the directory containing `stackfetch` itself in `STACKFETCH_SKIP_DIRS`. Mount a persistent volume at `/data` so unresolved deployment failures survive restarts (the image pre-creates `/data` owned by `1000:1000`).
