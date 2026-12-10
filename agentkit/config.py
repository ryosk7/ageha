"""The harness's settings file (agentkit.json; AGENTKIT_CONFIG in tests). It decides verdicts, so changing it is
reviewed by a person (.agent-policy.json)."""

from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def path() -> Path:
    return Path(os.environ.get("AGENTKIT_CONFIG") or ROOT / "agentkit.json")


class ConfigError(RuntimeError):
    pass


def get(key: str, default=None):
    """A setting, or `default` when the file does not exist. A file that exists but does not parse is an error,
    never silently the defaults: the settings decide verdicts."""
    try:
        return json.loads(path().read_text()).get(key, default)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read {key} from {path()}: {e}") from e
