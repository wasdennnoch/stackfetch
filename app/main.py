import logging
import os
import signal
import threading
from datetime import UTC, datetime, tzinfo
from zoneinfo import ZoneInfo

from cronsim import CronSim
from python_on_whales import DockerClient

from app.deployer import StackFailure, deploy_changed_dirs, prune_unused
from app.git_ops import sync_repo
from app.healthchecks import ping
from app.settings import Settings
from app.state import load_failed_stacks, save_failed_stacks

logger = logging.getLogger(__name__)


def _resolve_timezone() -> tzinfo:
    tz_name = os.environ.get("TZ", "").strip()
    return ZoneInfo(tz_name) if tz_name else UTC


def _next_run(expr: str, now: datetime) -> datetime:
    return next(CronSim(expr, now))


def _format_failures(failures: list[StackFailure]) -> str:
    return "\n\n".join(f"=== {failure.name} ===\n{failure.error}" for failure in failures)


def run_sync_cycle(
    settings: Settings,
    failed_stacks: dict[str, StackFailure] | None = None,
    pending_retries: set[str] | None = None,
) -> None:
    logger.info("Starting sync cycle")
    ping(settings.healthchecks_io_sync_url, event="start")

    try:
        result = sync_repo(repo_dir=settings.repo_dir, remote=settings.remote, branch=settings.branch)
    except Exception as exc:
        logger.exception("Sync cycle failed for %s", settings.repo_dir)
        ping(settings.healthchecks_io_sync_url, event="fail", body=str(exc))
        return

    tracked_failures = failed_stacks if failed_stacks is not None else {}
    retries = sorted(pending_retries) if pending_retries else []
    if pending_retries:
        pending_retries.clear()

    if result is None and not retries:
        if tracked_failures:
            names = ", ".join(tracked_failures)
            logger.error("Sync cycle completed with unresolved failures: %s", names)
            ping(
                settings.healthchecks_io_sync_url,
                event="fail",
                body=_format_failures(list(tracked_failures.values())),
            )
            return
        logger.info("Sync cycle completed: no changes")
        ping(settings.healthchecks_io_sync_url, event="success")
        return

    if result is not None:
        logger.info(
            "Pulled new changes %s..%s; changed directories: %s",
            result.old_rev[:7],
            result.new_rev[:7],
            ", ".join(result.changed_dirs) or "(none)",
        )
    if retries:
        logger.info("Retrying previously failed directories: %s", ", ".join(retries))

    dirs_to_deploy = sorted(set(result.changed_dirs if result is not None else []) | set(retries))
    failures = deploy_changed_dirs(
        repo_dir=settings.repo_dir,
        changed_dirs=dirs_to_deploy,
        skip_dirs=settings.skip_dirs,
        wait_timeout_seconds=settings.wait_timeout_seconds,
        old_rev=result.old_rev if result is not None else None,
        new_rev=result.new_rev if result is not None else None,
        retry_dirs=set(retries),
    )

    previous_state = dict(tracked_failures)
    for name in dirs_to_deploy:
        tracked_failures.pop(name, None)
    for failure in failures:
        tracked_failures[failure.name] = failure

    if tracked_failures != previous_state:
        save_failed_stacks(tracked_failures)

    if tracked_failures:
        names = ", ".join(tracked_failures)
        logger.error("Sync cycle failed; unresolved stacks: %s", names)
        ping(
            settings.healthchecks_io_sync_url,
            event="fail",
            body=_format_failures(list(tracked_failures.values())),
        )
        return

    logger.info("Sync cycle completed")
    ping(settings.healthchecks_io_sync_url, event="success")


def run_prune_cycle(settings: Settings, docker_client: DockerClient) -> None:
    logger.info("Starting prune cycle")
    ping(settings.healthchecks_io_prune_url, event="start")

    try:
        prune_unused(docker_client, all_images=settings.prune_all_images)
    except Exception as exc:
        logger.exception("Prune cycle failed")
        ping(settings.healthchecks_io_prune_url, event="fail", body=str(exc))
        return

    logger.info("Prune cycle completed")
    ping(settings.healthchecks_io_prune_url, event="success")


def main() -> None:
    settings = Settings()
    logging.basicConfig(
        level=settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    stop_event = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda _signum, _frame: stop_event.set())

    docker_client = DockerClient()
    failed_stacks = load_failed_stacks()
    pending_retries = set(failed_stacks)
    tz = _resolve_timezone()
    started_at = datetime.now(tz)
    next_sync = _next_run(settings.sync_cron, started_at)
    next_prune = _next_run(settings.prune_cron, started_at) if settings.prune_cron else None

    logger.info(
        "Starting stackfetch for %s (%s/%s, tz=%s, sync=%r, next_sync=%s, "
        "skip=%s, prune=%r, next_prune=%s, wait_timeout=%ss, pending_retries=%s)",
        settings.repo_dir,
        settings.remote,
        settings.branch,
        tz,
        settings.sync_cron,
        next_sync.isoformat(),
        settings.skip_dirs,
        settings.prune_cron,
        next_prune.isoformat() if next_prune is not None else "disabled",
        settings.wait_timeout_seconds,
        sorted(pending_retries),
    )

    while not stop_event.is_set():
        next_due = min(next_sync, next_prune) if next_prune is not None else next_sync
        delay = max(0.0, (next_due - datetime.now(tz)).total_seconds())
        if stop_event.wait(delay):
            break

        if datetime.now(tz) >= next_sync:
            run_sync_cycle(
                settings=settings,
                failed_stacks=failed_stacks,
                pending_retries=pending_retries,
            )
            next_sync = _next_run(settings.sync_cron, datetime.now(tz))

        if next_prune is not None and settings.prune_cron and datetime.now(tz) >= next_prune:
            run_prune_cycle(settings, docker_client)
            next_prune = _next_run(settings.prune_cron, datetime.now(tz))

    logger.info("Stopping stackfetch")


if __name__ == "__main__":  # pragma: no cover
    main()
