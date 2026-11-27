"""
config_loader.py — Load, validate, and resolve environment-variable
substitutions in config.json.

Supports ``"${ENV_VAR}"`` tokens in any JSON string value.

Ported verbatim from the signal-automation project — the substitution
logic is identical and provider-agnostic.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_ENV_PATTERN = re.compile(r"\$\{([^}]+)\}")


def _resolve_env(value: Any) -> Any:
    """Recursively replace ``${VAR}`` tokens with environment variable values."""
    if isinstance(value, str):
        def replacer(match: re.Match) -> str:
            var_name = match.group(1)
            resolved = os.environ.get(var_name)
            if resolved is None:
                logger.warning(
                    "Environment variable '%s' is not set; using empty string.", var_name
                )
                return ""
            return resolved

        return _ENV_PATTERN.sub(replacer, value)

    if isinstance(value, dict):
        return {k: _resolve_env(v) for k, v in value.items()}

    if isinstance(value, list):
        return [_resolve_env(item) for item in value]

    return value


def load_config(config_path: str = "config.json") -> dict:
    """
    Load *config_path*, resolve environment-variable tokens, and return the
    resulting dictionary.

    Raises
    ------
    FileNotFoundError
        If *config_path* does not exist.
    json.JSONDecodeError
        If the file is not valid JSON.
    """
    path = Path(config_path)
    if not path.is_file():
        raise FileNotFoundError(f"Config file not found: {path.resolve()}")

    with path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)

    resolved = _resolve_env(raw)
    logger.debug("Configuration loaded from '%s'.", path)
    return resolved
