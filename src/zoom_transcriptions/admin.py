"""Non-interactive config and credential commands, mirroring the interactive menu."""

from __future__ import annotations

import getpass
import sys

from .store import (
    ENV_PATH,
    AdminError,
    load_config,
    resolve_module_dir,
    save_config,
    validate_url,
    write_env,
)

MODULE_FIELDS = {
    "url": "D2L URL",
    "output_dir": "Output base folder",
    "folder_name": "Subfolder name",
}


def split_codes(values: list[str] | None) -> list[str]:
    """Expand ['INF2001,INF2003', 'INF2004'] into individual module codes."""
    codes: list[str] = []
    for value in values or []:
        for part in value.split(","):
            part = part.strip()
            if part:
                codes.append(part)
    return codes


def resolve_codes(modules: dict, codes: list[str]) -> list[str]:
    """Map codes case-insensitively to the keys stored in config.json."""
    resolved: list[str] = []
    unknown: list[str] = []
    for code in codes:
        upper = code.upper()
        match = next((key for key in modules if key.upper() == upper), None)
        if match is None:
            unknown.append(code)
        elif match not in resolved:
            resolved.append(match)
    if unknown:
        configured = ", ".join(modules) or "none"
        raise AdminError(
            f"Unknown module(s): {', '.join(unknown)}. Configured: {configured}"
        )
    return resolved


def _modules(config: dict) -> dict:
    return config.setdefault("modules", {})


def select_modules(modules: dict, codes: list[str]) -> dict:
    """Filter the configured modules down to the requested codes, keeping order."""
    if not codes:
        return modules
    resolved = resolve_codes(modules, codes)
    return {key: value for key, value in modules.items() if key in resolved}


def add_module(
    code: str,
    url: str | None,
    output_dir: str | None = None,
    folder_name: str | None = None,
    force: bool = False,
) -> str:
    if not code.strip():
        raise AdminError("A module code is required")
    code = code.strip().upper()
    config = load_config()
    modules = _modules(config)
    if code in modules:
        raise AdminError(f"Module {code} already exists")

    url = (url or "").strip()
    if not url:
        raise AdminError("--url is required with --add-module")
    problem = validate_url(url)
    if problem and not force:
        raise AdminError(f"{problem} (re-run with --force to save it anyway)")

    entry: dict[str, str] = {"url": url}
    if output_dir:
        entry["output_dir"] = output_dir.strip()
    entry["folder_name"] = (folder_name or "transcriptions").strip() or "transcriptions"
    modules[code] = entry
    save_config(config)
    return f"✅ Added {code}"


def edit_module(
    code: str,
    new_code: str | None = None,
    url: str | None = None,
    output_dir: str | None = None,
    folder_name: str | None = None,
    force: bool = False,
) -> str:
    config = load_config()
    modules = _modules(config)
    if not modules:
        raise AdminError("No modules configured")
    target = resolve_codes(modules, [code])[0]
    if url is None and output_dir is None and folder_name is None and not new_code:
        raise AdminError(
            "Nothing to change: pass --url, --output-dir, --folder-name or --new-code"
        )

    updated = dict(modules[target])
    if url is not None:
        url = url.strip()
        if not url:
            raise AdminError("--url cannot be empty")
        problem = validate_url(url)
        if problem and not force:
            raise AdminError(f"{problem} (re-run with --force to save it anyway)")
        updated["url"] = url
    if output_dir is not None:
        if not output_dir.strip():
            raise AdminError("--output-dir cannot be empty")
        updated["output_dir"] = output_dir.strip()
    if folder_name is not None:
        if not folder_name.strip():
            raise AdminError("--folder-name cannot be empty")
        updated["folder_name"] = folder_name.strip()

    renamed = (new_code or "").strip().upper()
    if renamed and renamed != target:
        if renamed in modules:
            raise AdminError(f"Module {renamed} already exists")
        config["modules"] = {
            (renamed if key == target else key): (updated if key == target else value)
            for key, value in modules.items()
        }
        saved_as = renamed
    else:
        modules[target] = updated
        saved_as = target

    save_config(config)
    return f"✅ Saved {saved_as}"


def remove_modules(codes: list[str], assume_yes: bool = False) -> str:
    config = load_config()
    modules = _modules(config)
    if not modules:
        raise AdminError("No modules configured")
    targets = resolve_codes(modules, codes)
    if not targets:
        raise AdminError("No modules selected")

    pretty = ", ".join(targets)
    if not assume_yes:
        if not sys.stdin.isatty():
            raise AdminError(
                "Refusing to delete without --yes in a non-interactive shell"
            )
        answer = input(f"Delete {pretty}? [y/N] ").strip().lower()
        if answer not in {"y", "yes"}:
            return "Nothing deleted"
    for target in targets:
        del modules[target]
    save_config(config)
    return f"🗑️  Deleted {pretty}"


def set_module_field(
    codes: list[str], field: str, value: str, force: bool = False
) -> str:
    if field not in MODULE_FIELDS:
        raise AdminError(
            f"Unknown field '{field}'. Choose from: {', '.join(MODULE_FIELDS)}"
        )
    value = (value or "").strip()
    if not value:
        raise AdminError(f"A value is required for {field}")
    if field == "url":
        problem = validate_url(value)
        if problem and not force:
            raise AdminError(f"{problem} (re-run with --force to save it anyway)")

    config = load_config()
    modules = _modules(config)
    if not modules:
        raise AdminError("No modules configured")
    targets = resolve_codes(modules, codes)
    if not targets:
        raise AdminError("No modules selected")
    for target in targets:
        modules[target][field] = value
    save_config(config)
    return f"✅ Updated {field} for {', '.join(targets)}"


def list_modules() -> str:
    config = load_config()
    modules = _modules(config)
    if not modules:
        return "No modules configured"

    rows = []
    for code, entry in modules.items():
        rows.append((code, str(resolve_module_dir(config, code, entry))))

    width = max(len(code) for code, _ in rows)
    return "\n".join(f"{code.ljust(width)}  {path}" for code, path in rows)


def set_credentials(
    email: str | None = None,
    password: str | None = None,
    base_url: str | None = None,
) -> str:
    updates: dict[str, str] = {}
    messages = []

    if email is not None:
        if not email.strip():
            raise AdminError("A non-empty email is required")
        updates["D2L_EMAIL"] = email.strip()
        messages.append("email")
    if password is not None:
        if not password:
            password = getpass.getpass("New D2L password: ")
            if not password:
                raise AdminError("No password entered")
        updates["D2L_PASSWORD"] = password
        messages.append("password")
    if base_url is not None:
        url = base_url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            raise AdminError("Base URL must start with http:// or https://")
        updates["D2L_BASE_URL"] = url
        messages.append("base URL")

    if not updates:
        raise AdminError("Nothing to update")

    write_env(updates)
    return f"✅ Updated {' and '.join(messages)} in {ENV_PATH.name}"
