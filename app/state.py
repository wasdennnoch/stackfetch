import json
import logging
from pathlib import Path

from app.deployer import StackFailure

STATE_FILE = Path("/data/state.json")

logger = logging.getLogger(__name__)


def load_failed_stacks(path: Path = STATE_FILE) -> dict[str, StackFailure]:
    if not path.exists():
        return {}

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to read state file %s: %s", path, exc)
        return {}

    raw = data.get("failed_stacks")
    if not isinstance(raw, dict):
        logger.warning("Ignoring invalid state file format in %s", path)
        return {}

    return {str(name): StackFailure(name=str(name), error=str(error)) for name, error in raw.items()}


def save_failed_stacks(
    failed_stacks: dict[str, StackFailure],
    path: Path = STATE_FILE,
) -> None:
    payload = {"failed_stacks": {name: failure.error for name, failure in sorted(failed_stacks.items())}}
    tmp_path = path.with_suffix(".json.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        tmp_path.replace(path)
    except OSError as exc:
        logger.warning("Failed to save state file %s: %s", path, exc)
