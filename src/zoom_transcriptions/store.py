"""Persistence for config.json and .env, shared by the CLI and the menu.

Both entry points write through these helpers so backups, atomic replacement and
comment preservation behave identically no matter how a change is made.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PACKAGE_DIR = Path(__file__).parent
CONFIG_PATH = PACKAGE_DIR / "config.json"
ENV_PATH = PACKAGE_DIR / ".env"
DEFAULT_BASE_URL = "https://xsite.singaporetech.edu.sg"


class AdminError(Exception):
    """A command could not be applied; the message is shown to the user."""


def _replace_atomically(path: Path, text: str) -> None:
    """Keep the previous file as a .bak, then swap in the new contents."""
    if path.exists():
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def load_config(path: Path = CONFIG_PATH) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise AdminError(f"{path.name} is invalid: {exc}") from exc


def save_config(config: dict, path: Path = CONFIG_PATH) -> None:
    """Write config.json atomically, keeping the previous file as a .bak."""
    _replace_atomically(path, json.dumps(config, indent=4, ensure_ascii=False) + "\n")


def read_env(path: Path = ENV_PATH) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        values[key.strip()] = value.strip()
    return values


def write_env(updates: dict[str, str], path: Path = ENV_PATH) -> None:
    """Update keys in .env in place, preserving comments and ordering.

    The previous file is kept as a .env.bak and the swap is atomic, so a crash
    mid-write cannot truncate the credentials file.
    """
    lines = (
        path.read_text(encoding="utf-8").splitlines()
        if path.exists()
        else ["# D2L Brightspace credentials"]
    )
    remaining = dict(updates)
    result = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in remaining:
                result.append(f"{key}={remaining.pop(key)}")
                continue
        result.append(line)
    for key, value in remaining.items():
        result.append(f"{key}={value}")
    _replace_atomically(path, "\n".join(result).rstrip("\n") + "\n")


def resolve_module_dir(
    config: dict,
    module_code: str,
    module_config: dict,
    output_dir_override: str | None = None,
) -> Path:
    """Resolve a module's transcript directory the same way the downloader does."""
    if output_dir_override:
        base = Path(output_dir_override)
    elif module_config.get("output_dir"):
        base = Path(module_config["output_dir"])
    else:
        base = Path(config.get("output_dir", "transcriptions"))
    return base / (module_config.get("folder_name") or module_code)


def validate_url(url: str) -> str | None:
    """Return a human-readable problem with the URL, or None if it looks valid."""
    if not url:
        return "A D2L LTI URL is required"
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return "URL must start with http:// or https://"
    org_units = parse_qs(parsed.query).get("ou", [])
    if not org_units or not org_units[0].isdigit():
        return (
            "URL is missing a numeric 'ou=' course id (use the D2L LTI quickLink URL)"
        )
    return None
