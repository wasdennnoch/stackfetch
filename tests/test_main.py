from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, call
from zoneinfo import ZoneInfo

import pytest

from app import main as app_main
from app.deployer import StackFailure
from app.git_ops import GitError, SyncResult
from app.settings import Settings


def _settings(**overrides: object) -> Settings:
    return Settings.model_validate({"repo_dir": Path("/tmp/repo"), **overrides})


def test_resolve_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TZ", raising=False)
    assert app_main._resolve_timezone() is UTC

    monkeypatch.setenv("TZ", "Europe/Berlin")
    assert app_main._resolve_timezone() == ZoneInfo("Europe/Berlin")


def test_run_sync_cycle_no_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_main, "sync_repo", lambda **_kwargs: None)
    deploy = MagicMock()
    ping = MagicMock()
    monkeypatch.setattr(app_main, "deploy_changed_dirs", deploy)
    monkeypatch.setattr(app_main, "ping", ping)

    app_main.run_sync_cycle(_settings(healthchecks_io_sync_url="https://hc-ping.com/sync"))
    deploy.assert_not_called()
    assert ping.call_args_list == [
        call("https://hc-ping.com/sync", event="start"),
        call("https://hc-ping.com/sync", event="success"),
    ]


@pytest.mark.parametrize(
    ("error", "expected_body"),
    [
        (GitError("network down"), "network down"),
        (PermissionError("permission denied"), "permission denied"),
    ],
)
def test_run_sync_cycle_handles_sync_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_body: str,
) -> None:
    def raise_error(**_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(app_main, "sync_repo", raise_error)
    deploy = MagicMock()
    ping = MagicMock()
    monkeypatch.setattr(app_main, "deploy_changed_dirs", deploy)
    monkeypatch.setattr(app_main, "ping", ping)

    app_main.run_sync_cycle(_settings(healthchecks_io_sync_url="https://hc-ping.com/sync"))
    deploy.assert_not_called()
    assert ping.call_args_list == [
        call("https://hc-ping.com/sync", event="start"),
        call("https://hc-ping.com/sync", event="fail", body=expected_body),
    ]


def test_run_sync_cycle_deploys_and_keeps_reporting_failures_until_resolved(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(skip_dirs=["adguard"], healthchecks_io_sync_url="https://hc-ping.com/sync")
    failed_stacks: dict[str, StackFailure] = {}
    ping = MagicMock()
    save = MagicMock()
    monkeypatch.setattr(app_main, "ping", ping)
    monkeypatch.setattr(app_main, "save_failed_stacks", save)

    monkeypatch.setattr(app_main, "sync_repo", lambda **_kwargs: SyncResult("1111111a", "2222222b", ["paperless"]))
    deploy = MagicMock(return_value=[StackFailure("paperless", "patch failed")])
    monkeypatch.setattr(app_main, "deploy_changed_dirs", deploy)
    app_main.run_sync_cycle(settings, failed_stacks)
    deploy.assert_called_once_with(
        repo_dir=Path("/tmp/repo"),
        changed_dirs=["paperless"],
        skip_dirs=["adguard"],
        wait_timeout_seconds=120,
        old_rev="1111111a",
        new_rev="2222222b",
        retry_dirs=set(),
    )
    save.assert_called_once_with({"paperless": StackFailure("paperless", "patch failed")})

    ping.reset_mock()
    deploy.reset_mock()
    save.reset_mock()
    monkeypatch.setattr(app_main, "sync_repo", lambda **_kwargs: None)
    app_main.run_sync_cycle(settings, failed_stacks)
    deploy.assert_not_called()
    save.assert_not_called()
    assert ping.call_args_list == [
        call("https://hc-ping.com/sync", event="start"),
        call("https://hc-ping.com/sync", event="fail", body="=== paperless ===\npatch failed"),
    ]

    ping.reset_mock()
    save.reset_mock()
    monkeypatch.setattr(app_main, "sync_repo", lambda **_kwargs: SyncResult("2222222b", "3333333c", ["traefik"]))
    deploy.return_value = []
    app_main.run_sync_cycle(settings, failed_stacks)
    save.assert_not_called()
    assert ping.call_args_list == [
        call("https://hc-ping.com/sync", event="start"),
        call("https://hc-ping.com/sync", event="fail", body="=== paperless ===\npatch failed"),
    ]

    ping.reset_mock()
    save.reset_mock()
    monkeypatch.setattr(app_main, "sync_repo", lambda **_kwargs: SyncResult("3333333c", "4444444d", ["paperless"]))
    app_main.run_sync_cycle(settings, failed_stacks)
    assert failed_stacks == {}
    save.assert_called_once_with({})
    assert ping.call_args_list == [
        call("https://hc-ping.com/sync", event="start"),
        call("https://hc-ping.com/sync", event="success"),
    ]


def test_run_sync_cycle_retries_persisted_failures_once(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = _settings(healthchecks_io_sync_url="https://hc-ping.com/sync")
    failed_stacks = {"paperless": StackFailure("paperless", "old error")}
    pending_retries = {"paperless"}
    ping = MagicMock()
    save = MagicMock()
    deploy = MagicMock(return_value=[])
    monkeypatch.setattr(app_main, "sync_repo", lambda **_kwargs: None)
    monkeypatch.setattr(app_main, "deploy_changed_dirs", deploy)
    monkeypatch.setattr(app_main, "ping", ping)
    monkeypatch.setattr(app_main, "save_failed_stacks", save)

    app_main.run_sync_cycle(settings, failed_stacks, pending_retries)
    deploy.assert_called_once_with(
        repo_dir=Path("/tmp/repo"),
        changed_dirs=["paperless"],
        skip_dirs=[],
        wait_timeout_seconds=120,
        old_rev=None,
        new_rev=None,
        retry_dirs={"paperless"},
    )
    assert pending_retries == set()
    assert failed_stacks == {}
    save.assert_called_once_with({})
    assert ping.call_args_list == [
        call("https://hc-ping.com/sync", event="start"),
        call("https://hc-ping.com/sync", event="success"),
    ]


def test_run_sync_cycle_deploys_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        app_main,
        "sync_repo",
        lambda **_kwargs: SyncResult("1111111aaa", "2222222bbb", ["paperless"]),
    )
    deploy = MagicMock(return_value=[])
    ping = MagicMock()
    monkeypatch.setattr(app_main, "deploy_changed_dirs", deploy)
    monkeypatch.setattr(app_main, "ping", ping)

    app_main.run_sync_cycle(_settings(healthchecks_io_sync_url="https://hc-ping.com/sync"))
    assert ping.call_args_list == [
        call("https://hc-ping.com/sync", event="start"),
        call("https://hc-ping.com/sync", event="success"),
    ]


def test_run_prune_cycle_success(monkeypatch: pytest.MonkeyPatch) -> None:
    prune = MagicMock()
    ping = MagicMock()
    monkeypatch.setattr(app_main, "prune_unused", prune)
    monkeypatch.setattr(app_main, "ping", ping)
    client = MagicMock()

    app_main.run_prune_cycle(
        _settings(prune_all_images=False, healthchecks_io_prune_url="https://hc-ping.com/prune"),
        client,
    )
    prune.assert_called_once_with(client, all_images=False)
    assert ping.call_args_list == [
        call("https://hc-ping.com/prune", event="start"),
        call("https://hc-ping.com/prune", event="success"),
    ]


def test_run_prune_cycle_reports_error(monkeypatch: pytest.MonkeyPatch) -> None:
    prune = MagicMock(side_effect=RuntimeError("daemon busy"))
    ping = MagicMock()
    monkeypatch.setattr(app_main, "prune_unused", prune)
    monkeypatch.setattr(app_main, "ping", ping)
    client = MagicMock()

    app_main.run_prune_cycle(
        _settings(prune_all_images=True, healthchecks_io_prune_url="https://hc-ping.com/prune"),
        client,
    )
    prune.assert_called_once_with(client, all_images=True)
    assert ping.call_args_list == [
        call("https://hc-ping.com/prune", event="start"),
        call("https://hc-ping.com/prune", event="fail", body="daemon busy"),
    ]


def test_main_runs_scheduled_sync_and_prune_and_stops_on_signal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("STACKFETCH_REPO_DIR", "/tmp/repo")
    monkeypatch.setenv("STACKFETCH_SYNC_CRON", "*/2 * * * *")
    monkeypatch.setenv("STACKFETCH_PRUNE_CRON", "*/2 * * * *")
    monkeypatch.delenv("TZ", raising=False)

    sync_cycle = MagicMock()
    prune_cycle = MagicMock()
    captured_handlers: dict[int, object] = {}

    class FakeEvent:
        def __init__(self) -> None:
            self._set = False
            self.waits = 0

        def is_set(self) -> bool:
            return self._set

        def set(self) -> None:
            self._set = True

        def wait(self, _timeout: float) -> bool:
            self.waits += 1
            if self.waits >= 2:
                self._set = True
                return True
            return False

    times = iter(
        [
            datetime(2026, 12, 22, 10, 0, 0, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 1, 0, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 2, 0, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 2, 1, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 2, 2, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 2, 3, tzinfo=UTC),
            datetime(2026, 12, 22, 10, 2, 4, tzinfo=UTC),
        ]
    )

    class FakeDateTime:
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            return next(times)

    monkeypatch.setattr(app_main, "datetime", FakeDateTime)
    monkeypatch.setattr(app_main, "load_failed_stacks", lambda: {})
    monkeypatch.setattr(app_main, "run_sync_cycle", sync_cycle)
    monkeypatch.setattr(app_main, "run_prune_cycle", prune_cycle)
    monkeypatch.setattr(app_main, "DockerClient", MagicMock())
    monkeypatch.setattr(app_main.threading, "Event", FakeEvent)
    monkeypatch.setattr(
        app_main.signal,
        "signal",
        lambda sig, handler: captured_handlers.__setitem__(sig, handler),
    )

    app_main.main()
    sync_cycle.assert_called_once()
    prune_cycle.assert_called_once()
    assert len(captured_handlers) == 2
