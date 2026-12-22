import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from python_on_whales import DockerClient

from app.settings import DEFAULT_WAIT_TIMEOUT_SECONDS

COMPOSE_FILENAMES = ("compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml")
SERVICE_LABEL = "com.docker.compose.service"
MAX_OUTPUT_CHARS = 100_000

logger = logging.getLogger(__name__)

ComposeClientFactory = Callable[[Path, Path], DockerClient]


class DeployError(RuntimeError):
    """Raised when deploying a stack fails, carrying captured command output."""


@dataclass(frozen=True, slots=True)
class StackFailure:
    name: str
    error: str


def find_compose_file(stack_dir: Path) -> Path | None:
    for filename in COMPOSE_FILENAMES:
        candidate = stack_dir / filename
        if candidate.is_file():
            return candidate
    return None


def _default_compose_client(stack_dir: Path, compose_file: Path) -> DockerClient:
    return DockerClient(
        compose_files=[compose_file],
        compose_project_directory=stack_dir,
    )


def _running_services(client: DockerClient) -> set[str]:
    services: set[str] = set()
    for container in client.compose.ps():
        labels = container.config.labels or {}
        if container.state.running and (name := labels.get(SERVICE_LABEL)):
            services.add(name)
    return services


def _consume_stream(
    lines: Iterable[tuple[str, bytes]],
    output_buffer: list[str],
    stack_name: str,
    step: str,
) -> None:
    for _source, raw_line in lines:
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            continue
        logger.info("[%s:%s] %s", stack_name, step, line)
        output_buffer.append(line)


def _format_deploy_error(exc: Exception, output_buffer: list[str]) -> str:
    message = str(exc).strip()
    output = "\n".join(output_buffer)[-MAX_OUTPUT_CHARS:].strip()
    if output and output not in message:
        return f"{message}\n\nCommand output:\n{output}"
    return message


def deploy_stack(
    stack_dir: Path,
    compose_file: Path,
    *,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
    client_factory: ComposeClientFactory = _default_compose_client,
) -> None:
    client = client_factory(stack_dir, compose_file)
    output_buffer: list[str] = []

    try:
        # Build before recreating so a failed build leaves running containers untouched.
        logger.info("Building %s", stack_dir.name)
        # Avoid progress="plain": python-on-whales passes it after `build`, triggering a CLI warning.
        # BUILDKIT_PROGRESS=plain in the container environment gives the same plain output cleanly.
        build_stream = client.compose.build(stream_logs=True)
        _consume_stream(
            lines=build_stream,
            output_buffer=output_buffer,
            stack_name=stack_dir.name,
            step="build",
        )

        config = client.compose.config()
        service_names = sorted((config.services or {}).keys())
        if not service_names:
            logger.info("No services defined in %s", stack_dir.name)
            return

        running = _running_services(client)
        wait_for_health = wait_timeout_seconds > 0
        for service in service_names:
            if service in running:
                logger.info("Recreating running service %s/%s", stack_dir.name, service)
                up_stream = client.compose.up(
                    services=[service],
                    detach=True,
                    dependencies=False,
                    wait=wait_for_health,
                    wait_timeout=wait_timeout_seconds if wait_for_health else None,
                    color=False,
                    stream_logs=True,
                )
            else:
                logger.info("Updating stopped service %s/%s without starting", stack_dir.name, service)
                up_stream = client.compose.up(
                    services=[service],
                    start=False,
                    dependencies=False,
                    color=False,
                    stream_logs=True,
                )
            _consume_stream(
                lines=up_stream,
                output_buffer=output_buffer,
                stack_name=stack_dir.name,
                step=f"up:{service}",
            )
    except Exception as exc:
        raise DeployError(_format_deploy_error(exc, output_buffer)) from exc


def deploy_changed_dirs(
    repo_dir: Path,
    changed_dirs: list[str],
    skip_dirs: list[str],
    *,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
    client_factory: ComposeClientFactory = _default_compose_client,
) -> list[StackFailure]:
    skipped = set(skip_dirs)
    failures: list[StackFailure] = []

    for name in changed_dirs:
        if name in skipped:
            logger.info("Skipping excluded directory: %s", name)
            continue

        stack_dir = repo_dir / name
        compose_file = find_compose_file(stack_dir)
        if compose_file is None:
            logger.info("Skipping %s (no compose file)", name)
            continue

        logger.info("Deploying %s", name)
        try:
            deploy_stack(
                stack_dir=stack_dir,
                compose_file=compose_file,
                wait_timeout_seconds=wait_timeout_seconds,
                client_factory=client_factory,
            )
        except Exception as exc:
            logger.exception("Failed to deploy %s", name)
            failures.append(StackFailure(name=name, error=str(exc)))
        else:
            logger.info("Deployed %s", name)

    return failures


def prune_unused(docker_client: DockerClient, *, all_images: bool) -> None:
    # Avoid system.prune so intentionally stopped containers are preserved.
    image_output = docker_client.image.prune(all=all_images)
    if image_output.strip():
        logger.info("Pruned images: %s", image_output.strip())
    # python-on-whales types stream_logs=True as tuple[str, bytes], but stream_buildx_logs yields str.
    raw_buildx = cast(Iterable[str], docker_client.buildx.prune(stream_logs=True))
    buildx_lines = [line.strip() for line in raw_buildx if line.strip()]
    for line in buildx_lines:
        logger.info("[buildx:prune] %s", line)
    if not buildx_lines:
        logger.info("Pruned dangling build cache")
