import logging
import tempfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from python_on_whales import DockerClient

from app.git_ops import changed_files_in_dir, show_file
from app.settings import DEFAULT_WAIT_TIMEOUT_SECONDS

COMPOSE_FILENAMES = ("compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml")
SERVICE_LABEL = "com.docker.compose.service"
NETWORK_SERVICE_PREFIX = "service:"
NETWORK_CONTAINER_PREFIX = "container:"
MAX_OUTPUT_CHARS = 100_000

logger = logging.getLogger(__name__)

ComposeClientFactory = Callable[[Path, Path], DockerClient]


class DeployError(RuntimeError):
    """Raised when deploying a stack fails, carrying captured command output."""


@dataclass(frozen=True, slots=True)
class StackFailure:
    name: str
    error: str


@dataclass(frozen=True, slots=True)
class _ServiceContainer:
    container_id: str
    running: bool
    network_mode: str | None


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


def _inspect_services(client: DockerClient) -> dict[str, _ServiceContainer]:
    states: dict[str, _ServiceContainer] = {}
    for container in client.compose.ps(all=True):
        labels = container.config.labels or {}
        if name := labels.get(SERVICE_LABEL):
            network_mode = container.host_config.network_mode if container.host_config else None
            states[name] = _ServiceContainer(
                container_id=container.id,
                running=bool(container.state.running),
                network_mode=network_mode,
            )
    return states


def _network_dependency(service_cfg: dict[str, Any]) -> str | None:
    network_mode = service_cfg.get("network_mode")
    if isinstance(network_mode, str) and network_mode.startswith(NETWORK_SERVICE_PREFIX):
        return network_mode.removeprefix(NETWORK_SERVICE_PREFIX) or None
    return None


def _order_services(services: dict[str, Any]) -> list[str]:
    names = sorted(services.keys())
    deps = {
        name: target
        for name in names
        if isinstance(services[name], dict)
        and (target := _network_dependency(services[name])) is not None
        and target in services
    }

    ordered: list[str] = []
    remaining = list(names)
    placed: set[str] = set()
    while remaining:
        ready = [name for name in remaining if deps.get(name) is None or deps[name] in placed]
        if not ready:
            ordered.extend(remaining)
            break
        next_name = ready[0]
        ordered.append(next_name)
        placed.add(next_name)
        remaining.remove(next_name)
    return ordered


def _needs_network_recreate(
    service: str,
    target: str | None,
    recreated: set[str],
    service_states: dict[str, _ServiceContainer],
    current_ids: dict[str, str],
) -> bool:
    if target is None:
        return False
    if target in recreated:
        return True
    state = service_states.get(service)
    target_id = current_ids.get(target)
    if state is None or target_id is None:
        return False
    return state.network_mode != f"{NETWORK_CONTAINER_PREFIX}{target_id}"


def _fetch_service_container_id(client: DockerClient, service: str) -> str | None:
    for container in client.compose.ps(services=[service], all=True):
        labels = container.config.labels or {}
        if labels.get(SERVICE_LABEL) == service:
            return container.id
    return None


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


def _load_old_compose_services(
    repo_dir: Path,
    stack_dir: Path,
    compose_file: Path,
    old_rev: str,
    client_factory: ComposeClientFactory,
) -> dict[str, Any] | None:
    rel_compose = compose_file.relative_to(repo_dir)
    old_content = show_file(repo_dir=repo_dir, rev=old_rev, relative_path=rel_compose)
    if old_content is None:
        return None

    try:
        with tempfile.NamedTemporaryFile(mode="w", suffix=compose_file.suffix, encoding="utf-8") as tmp:
            tmp.write(old_content)
            tmp.flush()
            old_client = client_factory(stack_dir, Path(tmp.name))
            old_config = old_client.compose.config(return_json=True)
    except Exception:
        logger.warning(
            "Could not read previous compose config for %s; rebuilding all buildable services",
            stack_dir.name,
        )
        return None

    return old_config.get("services") or {}


def _build_depends_on_files(build_cfg: dict[str, Any], stack_dir: Path, changed_files: set[Path]) -> bool:
    raw_context = build_cfg.get("context")
    context_path = (stack_dir / raw_context).resolve() if raw_context else stack_dir.resolve()
    raw_dockerfile = build_cfg.get("dockerfile")
    dockerfile_path = (context_path / raw_dockerfile).resolve() if raw_dockerfile else None

    for path in changed_files:
        if path == context_path or path.is_relative_to(context_path):
            return True
        if dockerfile_path is not None and path == dockerfile_path:
            return True
    return False


def _select_services_to_build(
    *,
    stack_dir: Path,
    compose_file: Path,
    services: dict[str, Any],
    repo_dir: Path | None,
    old_rev: str | None,
    new_rev: str | None,
    client_factory: ComposeClientFactory,
) -> list[str]:
    buildable = sorted(name for name, cfg in services.items() if isinstance(cfg, dict) and cfg.get("build") is not None)
    if not buildable or repo_dir is None or old_rev is None or new_rev is None:
        return buildable

    old_services = _load_old_compose_services(
        repo_dir=repo_dir,
        stack_dir=stack_dir,
        compose_file=compose_file,
        old_rev=old_rev,
        client_factory=client_factory,
    )
    if old_services is None:
        return buildable

    changed_files = set(
        changed_files_in_dir(repo_dir=repo_dir, old_rev=old_rev, new_rev=new_rev, dir_name=stack_dir.name)
    )
    # Ignore the compose file itself for context matching; build-config edits are caught by dict comparison.
    context_changed_files = changed_files - {compose_file.resolve()}

    selected: list[str] = []
    for name in buildable:
        old_service = old_services.get(name)
        current_build = services[name].get("build")
        if not isinstance(old_service, dict) or old_service.get("build") != current_build:
            selected.append(name)
            continue
        if isinstance(current_build, dict) and _build_depends_on_files(current_build, stack_dir, context_changed_files):
            selected.append(name)
    return selected


def deploy_stack(
    stack_dir: Path,
    compose_file: Path,
    *,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
    repo_dir: Path | None = None,
    old_rev: str | None = None,
    new_rev: str | None = None,
    client_factory: ComposeClientFactory = _default_compose_client,
) -> None:
    client = client_factory(stack_dir, compose_file)
    output_buffer: list[str] = []

    try:
        config = client.compose.config(return_json=True)
        services: dict[str, Any] = config.get("services") or {}
        service_names = _order_services(services)
        network_deps = {
            name: target
            for name in service_names
            if isinstance(services[name], dict) and (target := _network_dependency(services[name])) is not None
        }
        referenced_targets = set(network_deps.values())

        services_to_build = _select_services_to_build(
            stack_dir=stack_dir,
            compose_file=compose_file,
            services=services,
            repo_dir=repo_dir,
            old_rev=old_rev,
            new_rev=new_rev,
            client_factory=client_factory,
        )
        if services_to_build:
            # Build before recreating so a failed build leaves running containers untouched.
            logger.info("Building %s: %s", stack_dir.name, ", ".join(services_to_build))
            # Avoid progress="plain": python-on-whales passes it after `build`, triggering a CLI warning.
            # BUILDKIT_PROGRESS=plain in the container environment gives the same plain output cleanly.
            build_stream = client.compose.build(services=services_to_build, stream_logs=True)
            _consume_stream(
                lines=build_stream,
                output_buffer=output_buffer,
                stack_name=stack_dir.name,
                step="build",
            )
        else:
            logger.info("No buildable services changed in %s; skipping build", stack_dir.name)

        if not service_names:
            logger.info("No services defined in %s", stack_dir.name)
            return

        service_states = _inspect_services(client)
        current_ids = {name: state.container_id for name, state in service_states.items()}
        recreated: set[str] = set()
        wait_for_health = wait_timeout_seconds > 0

        for service in service_names:
            state = service_states.get(service)
            is_running = state.running if state is not None else False
            target = network_deps.get(service)
            force_recreate = _needs_network_recreate(
                service=service,
                target=target,
                recreated=recreated,
                service_states=service_states,
                current_ids=current_ids,
            )
            if force_recreate:
                logger.info(
                    "Force-recreating %s/%s because network target %s was recreated or stale",
                    stack_dir.name,
                    service,
                    target,
                )

            if is_running:
                logger.info("Recreating running service %s/%s", stack_dir.name, service)
                up_stream = client.compose.up(
                    services=[service],
                    detach=True,
                    dependencies=False,
                    force_recreate=force_recreate,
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
                    force_recreate=force_recreate,
                    color=False,
                    stream_logs=True,
                )
            _consume_stream(
                lines=up_stream,
                output_buffer=output_buffer,
                stack_name=stack_dir.name,
                step=f"up:{service}",
            )

            if service in referenced_targets:
                previous_id = current_ids.get(service)
                after_id = _fetch_service_container_id(client, service)
                if after_id is not None:
                    current_ids[service] = after_id
                if force_recreate or after_id != previous_id:
                    recreated.add(service)
    except Exception as exc:
        raise DeployError(_format_deploy_error(exc, output_buffer)) from exc


def deploy_changed_dirs(
    repo_dir: Path,
    changed_dirs: list[str],
    skip_dirs: list[str],
    *,
    wait_timeout_seconds: int = DEFAULT_WAIT_TIMEOUT_SECONDS,
    old_rev: str | None = None,
    new_rev: str | None = None,
    retry_dirs: set[str] | None = None,
    client_factory: ComposeClientFactory = _default_compose_client,
) -> list[StackFailure]:
    skipped = set(skip_dirs)
    retries = retry_dirs or set()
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
        use_diff = name not in retries
        try:
            deploy_stack(
                stack_dir=stack_dir,
                compose_file=compose_file,
                wait_timeout_seconds=wait_timeout_seconds,
                repo_dir=repo_dir if use_diff else None,
                old_rev=old_rev if use_diff else None,
                new_rev=new_rev if use_diff else None,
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
