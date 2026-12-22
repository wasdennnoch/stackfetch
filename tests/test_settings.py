from pathlib import Path

import pytest

from app.settings import Settings


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, []),
        ("", []),
        ("adguard", ["adguard"]),
        ("adguard, adguard-sync , , stackfetch", ["adguard", "adguard-sync", "stackfetch"]),
        (["adguard", " stackfetch ", ""], ["adguard", "stackfetch"]),
    ],
)
def test_parse_skip_dirs(raw: str | list[str] | None, expected: list[str]) -> None:
    settings = Settings.model_validate({"repo_dir": Path("/tmp/repo"), "skip_dirs": raw})
    assert settings.skip_dirs == expected


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STACKFETCH_REPO_DIR", "/home/user/docker")
    monkeypatch.setenv("STACKFETCH_SKIP_DIRS", "adguard,adguard-sync")
    monkeypatch.setenv("STACKFETCH_SYNC_CRON", "*/5 * * * *")
    monkeypatch.setenv("STACKFETCH_PRUNE_CRON", "")
    monkeypatch.setenv("STACKFETCH_PRUNE_ALL_IMAGES", "false")
    monkeypatch.setenv("STACKFETCH_WAIT_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("STACKFETCH_HEALTHCHECKS_IO_SYNC_URL", "https://hc-ping.com/sync")
    monkeypatch.setenv("STACKFETCH_HEALTHCHECKS_IO_PRUNE_URL", "  ")

    settings = Settings(_env_file=None)
    assert settings.repo_dir == Path("/home/user/docker")
    assert settings.branch == "main"
    assert settings.skip_dirs == ["adguard", "adguard-sync"]
    assert settings.sync_cron == "*/5 * * * *"
    assert settings.prune_cron is None
    assert settings.prune_all_images is False
    assert settings.wait_timeout_seconds == 0
    assert settings.healthchecks_io_sync_url == "https://hc-ping.com/sync"
    assert settings.healthchecks_io_prune_url is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("sync_cron", ""),
        ("sync_cron", "not a cron"),
        ("sync_cron", "60 * * * *"),
        ("prune_cron", "invalid"),
    ],
)
def test_settings_rejects_invalid_cron(field: str, value: str) -> None:
    with pytest.raises(ValueError, match="Invalid cron expression"):
        Settings.model_validate({"repo_dir": Path("/tmp/repo"), field: value})


def test_settings_rejects_negative_wait_timeout() -> None:
    with pytest.raises(ValueError):
        Settings.model_validate({"repo_dir": Path("/tmp/repo"), "wait_timeout_seconds": -1})
