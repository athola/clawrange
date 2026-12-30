"""Small JSON state files, and where the heartbeat stamps live.

``digest`` writes the stamps and ``watchdog`` reads them, so the path is
spelled once, here.
"""

import json
import os


def heartbeat_seen_path() -> str:
    return os.getenv("HEARTBEAT_SEEN_PATH", "/data/heartbeat_seen.json")


def read_json(path: str) -> dict:
    """The JSON object in ``path``; {} when it is missing or unreadable."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: str, data: dict) -> None:
    """Replace ``path`` in one step: a crash never leaves half a file.

    Raises OSError, so each caller logs a failure in its own words.
    """
    tmp = f"{path}.tmp"
    with open(tmp, "w") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)
