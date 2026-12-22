from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from app.deployer import (
    DeployError,
    StackFailure,
    _default_compose_client,
    deploy_changed_dirs,
    deploy_stack,
    find_compose_file,
    prune_unused,
)


def _make_client(
    services: list[str] | dict[str, dict[str, object]],
    running_services: list[str],
    *,
    build_output: list[tuple[str, bytes]] | None = None,
    build_error: Exception | None = None,
) -> MagicMock:
    client = MagicMock()
    if build_error is not None:

        def fail_build(**_kwargs: object):
            yield ("stdout", b"step 1: starting\n")
            yield ("stderr", b"\n")
            raise build_error

        client.compose.build.side_effect = fail_build
    else:
        client.compose.build.return_value = build_output or [("stdout", b"built ok\n")]
    client.compose.up.return_value = [("stderr", b"Container recreated\n")]
    service_map = services if isinstance(services, dict) else {name: {} for name in services}
    client.compose.config.return_value = {"services": service_map}
    client.compose.ps.return_value = [
        SimpleNamespace(
            state=SimpleNamespace(running=True),
            config=SimpleNamespace(labels={"com.docker.compose.service": name}),
        )
        for name in running_services
    ] + [
        SimpleNamespace(
            state=SimpleNamespace(running=False),
            config=SimpleNamespace(labels={"com.docker.compose.service": "stopped-extra"}),
        )
    ]
    return client


@pytest.mark.parametrize(
    "filename",
    ["compose.yml", "compose.yaml", "docker-compose.yml", "docker-compose.yaml"],
)
def test_find_compose_file(tmp_path: Path, filename: str) -> None:
    target = tmp_path / filename
    target.write_text("services: {}\n")
    assert find_compose_file(tmp_path) == target


def test_find_compose_file_returns_none(tmp_path: Path) -> None:
    assert find_compose_file(tmp_path) is None


def test_default_compose_client_configures_project_paths(tmp_path: Path) -> None:
    compose_file = tmp_path / "compose.yml"
    compose_file.write_text("services: {}\n")
    client = _default_compose_client(tmp_path, compose_file)
    assert client.client_config.compose_files == [compose_file]
    assert client.client_config.compose_project_directory == tmp_path


@pytest.mark.parametrize(
    ("wait_timeout_seconds", "expected_wait", "expected_timeout"),
    [
        (120, True, 120),
        (0, False, None),
    ],
)
def test_deploy_stack_restarts_running_and_preserves_stopped(
    tmp_path: Path,
    wait_timeout_seconds: int,
    expected_wait: bool,
    expected_timeout: int | None,
) -> None:
    compose_file = tmp_path / "compose.yml"
    client = _make_client(["app", "db", "worker"], running_services=["app", "db"])

    deploy_stack(
        tmp_path,
        compose_file,
        wait_timeout_seconds=wait_timeout_seconds,
        client_factory=lambda _d, _f: client,
    )

    client.compose.build.assert_not_called()
    assert [call.kwargs for call in client.compose.up.call_args_list] == [
        {
            "services": ["app"],
            "detach": True,
            "dependencies": False,
            "wait": expected_wait,
            "wait_timeout": expected_timeout,
            "color": False,
            "stream_logs": True,
        },
        {
            "services": ["db"],
            "detach": True,
            "dependencies": False,
            "wait": expected_wait,
            "wait_timeout": expected_timeout,
            "color": False,
            "stream_logs": True,
        },
        {"services": ["worker"], "start": False, "dependencies": False, "color": False, "stream_logs": True},
    ]


def test_deploy_stack_stops_when_build_fails(tmp_path: Path) -> None:
    compose_file = tmp_path / "compose.yml"
    client = _make_client(
        {"app": {"build": {"context": "."}}},
        running_services=["app"],
        build_error=RuntimeError("boom"),
    )

    with pytest.raises(DeployError, match="boom") as exc_info:
        deploy_stack(tmp_path, compose_file, client_factory=lambda _d, _f: client)

    assert "step 1: starting" in str(exc_info.value)
    client.compose.up.assert_not_called()


def test_deploy_stack_error_without_stream_output(tmp_path: Path) -> None:
    compose_file = tmp_path / "compose.yml"
    client = _make_client({"app": {"build": {"context": "."}}}, running_services=["app"])
    client.compose.build.side_effect = RuntimeError("docker unavailable")

    with pytest.raises(DeployError, match="^docker unavailable$"):
        deploy_stack(tmp_path, compose_file, client_factory=lambda _d, _f: client)


def test_deploy_stack_handles_empty_services(tmp_path: Path) -> None:
    compose_file = tmp_path / "compose.yml"
    client = _make_client([], running_services=[])

    deploy_stack(tmp_path, compose_file, client_factory=lambda _d, _f: client)

    client.compose.build.assert_not_called()
    client.compose.up.assert_not_called()


@pytest.mark.parametrize(
    ("old_services", "changed_rel_paths", "expected_build"),
    [
        (
            {
                "forgejo": {"image": "forgejo:16"},
                "hasher": {"build": {"context": "hasher"}},
                "modbot": {"build": {"context": "orwell"}},
            },
            ["wd/compose.yml"],
            [],
        ),
        (
            {
                "forgejo": {"image": "forgejo:17"},
                "hasher": {"build": {"context": "hasher"}},
                "modbot": {"build": {"context": "orwell"}},
            },
            ["wd/hasher/main.py"],
            ["hasher"],
        ),
        (
            {
                "forgejo": {"image": "forgejo:17"},
                "hasher": {"build": {"context": "hasher", "dockerfile": "../docker/hasher.Dockerfile"}},
                "modbot": {"build": {"context": "orwell"}},
            },
            ["wd/docker/hasher.Dockerfile"],
            ["hasher"],
        ),
        (
            {
                "forgejo": {"image": "forgejo:17"},
                "hasher": {"build": {"context": "hasher", "args": {"A": "1"}}},
                "modbot": {"build": {"context": "orwell"}},
            },
            ["wd/compose.yml"],
            ["hasher"],
        ),
        (
            {"forgejo": {"image": "forgejo:17"}},
            ["wd/compose.yml"],
            ["hasher", "modbot"],
        ),
    ],
)
def test_deploy_stack_builds_only_changed_services(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_services: dict[str, dict[str, object]],
    changed_rel_paths: list[str],
    expected_build: list[str],
) -> None:
    stack_dir = tmp_path / "wd"
    stack_dir.mkdir()
    compose_file = stack_dir / "compose.yml"
    compose_file.write_text("services: {}\n")

    current_services: dict[str, dict[str, object]] = {
        "forgejo": {"image": "forgejo:17"},
        "hasher": {"build": {"context": "hasher", "dockerfile": "../docker/hasher.Dockerfile"}}
        if "docker/hasher.Dockerfile" in "".join(changed_rel_paths)
        else {"build": {"context": "hasher"}},
        "modbot": {"build": {"context": "orwell"}},
    }
    current_client = _make_client(current_services, running_services=["forgejo", "hasher", "modbot"])
    old_client = _make_client(old_services, running_services=[])

    monkeypatch.setattr("app.deployer.show_file", lambda **_kwargs: "services: {}\n")
    monkeypatch.setattr(
        "app.deployer.changed_files_in_dir",
        lambda **_kwargs: [(tmp_path / rel).resolve() for rel in changed_rel_paths],
    )

    def factory(_d: Path, file_path: Path) -> MagicMock:
        return current_client if file_path == compose_file else old_client

    deploy_stack(
        stack_dir=stack_dir,
        compose_file=compose_file,
        repo_dir=tmp_path,
        old_rev="111",
        new_rev="222",
        client_factory=factory,
    )

    if expected_build:
        current_client.compose.build.assert_called_once_with(services=expected_build, stream_logs=True)
    else:
        current_client.compose.build.assert_not_called()


@pytest.mark.parametrize("old_content", [None, "invalid: yaml"])
def test_deploy_stack_rebuilds_all_when_old_config_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_content: str | None,
) -> None:
    stack_dir = tmp_path / "wd"
    stack_dir.mkdir()
    compose_file = stack_dir / "compose.yml"
    compose_file.write_text("services: {}\n")

    current_client = _make_client(
        {"hasher": {"build": {"context": "hasher"}}, "modbot": {"build": {"context": "orwell"}}},
        running_services=["hasher", "modbot"],
    )
    old_client = _make_client({}, running_services=[])
    old_client.compose.config.side_effect = RuntimeError("bad compose")

    monkeypatch.setattr("app.deployer.show_file", lambda **_kwargs: old_content)

    def factory(_d: Path, file_path: Path) -> MagicMock:
        return current_client if file_path == compose_file else old_client

    deploy_stack(
        stack_dir=stack_dir,
        compose_file=compose_file,
        repo_dir=tmp_path,
        old_rev="111",
        new_rev="222",
        client_factory=factory,
    )
    current_client.compose.build.assert_called_once_with(services=["hasher", "modbot"], stream_logs=True)


def test_deploy_changed_dirs_skips_and_continues_on_failure(tmp_path: Path) -> None:
    for name in ("adguard", "broken", "good"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "compose.yml").write_text("services: {}\n")
    (tmp_path / "docs").mkdir()

    def factory(stack_dir: Path, _compose_file: Path) -> MagicMock:
        if stack_dir.name == "broken":
            return _make_client({"app": {"build": {"context": "."}}}, ["app"], build_error=RuntimeError("fail"))
        return _make_client({"app": {"build": {"context": "."}}}, ["app"])

    failures = deploy_changed_dirs(
        tmp_path,
        changed_dirs=["adguard", "docs", "broken", "good"],
        skip_dirs=["adguard"],
        client_factory=factory,
    )
    assert len(failures) == 1
    assert isinstance(failures[0], StackFailure)
    assert failures[0].name == "broken"
    assert "fail" in failures[0].error
    assert "step 1: starting" in failures[0].error


def test_deploy_changed_dirs_omits_diff_for_retry_dirs(tmp_path: Path) -> None:
    stack_dir = tmp_path / "wd"
    stack_dir.mkdir()
    compose_file = stack_dir / "compose.yml"
    compose_file.write_text("services: {}\n")
    client = _make_client({"hasher": {"build": {"context": "hasher"}}}, ["hasher"])

    deploy_changed_dirs(
        tmp_path,
        changed_dirs=["wd"],
        skip_dirs=[],
        old_rev="111",
        new_rev="222",
        retry_dirs={"wd"},
        client_factory=lambda _d, _f: client,
    )
    client.compose.build.assert_called_once_with(services=["hasher"], stream_logs=True)


@pytest.mark.parametrize(
    ("all_images", "buildx_output"),
    [
        (True, ["Total reclaimed space: 5MB\n", "\n"]),
        (False, []),
    ],
)
def test_prune_unused(all_images: bool, buildx_output: list[str]) -> None:
    client = MagicMock()
    client.image.prune.return_value = "Total reclaimed space: 10MB\n"
    client.buildx.prune.return_value = iter(buildx_output)

    prune_unused(client, all_images=all_images)

    client.image.prune.assert_called_once_with(all=all_images)
    client.buildx.prune.assert_called_once_with(stream_logs=True)
    client.system.prune.assert_not_called()
