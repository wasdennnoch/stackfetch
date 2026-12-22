import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app import state
from app.deployer import StackFailure
from app.state import load_failed_stacks, save_failed_stacks


def test_load_failed_stacks_missing_file(tmp_path: Path) -> None:
    assert load_failed_stacks(tmp_path / "missing.json") == {}


def test_save_and_load_failed_stacks_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "state.json"
    failures = {
        "traefik": StackFailure("traefik", "port in use"),
        "paperless": StackFailure("paperless", "patch failed"),
    }

    save_failed_stacks(failures, path)
    assert not path.with_suffix(".json.tmp").exists()
    assert load_failed_stacks(path) == failures


@pytest.mark.parametrize("content", ["{not json", json.dumps({"failed_stacks": ["bad"]}), json.dumps({})])
def test_load_failed_stacks_invalid_content(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    content: str,
) -> None:
    path = tmp_path / "state.json"
    path.write_text(content, encoding="utf-8")

    with caplog.at_level("WARNING", logger=state.logger.name):
        assert load_failed_stacks(path) == {}
    assert "state file" in caplog.text


def test_save_failed_stacks_swallows_os_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(Path, "write_text", MagicMock(side_effect=PermissionError("read-only")))

    with caplog.at_level("WARNING", logger=state.logger.name):
        save_failed_stacks({"paperless": StackFailure("paperless", "boom")}, tmp_path / "state.json")
    assert "Failed to save state file" in caplog.text
