"""CLI tool for managing persistent admin password authentication (hot-reloaded by backend).

Usage:
    python -m backend.auth_cli reset
    python -m backend.auth_cli set-password [--password <pwd>]
    python -m backend.auth_cli status
"""
from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path
from typing import Optional

from .auth import (
    AUTH_FILE_NAME,
    AUTH_FILE_VERSION,
    AuthError,
    _now_iso,
    generate_cookie_secret,
    hash_secret,
    read_auth_file,
    validate_password,
    write_auth_file,
)
from .config import Config


def _auth_file_path(recordings_dir: Optional[str] = None) -> Path:
    if recordings_dir:
        return Path(recordings_dir) / AUTH_FILE_NAME
    cfg = Config.from_env()
    return Path(cfg.recordings_dir) / AUTH_FILE_NAME


def _load_existing(path: Path) -> dict:
    try:
        data = read_auth_file(path)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def cmd_reset(path: Path) -> int:
    existing = _load_existing(path)
    payload = {
        "version": AUTH_FILE_VERSION,
        "admin_password_hash": None,
        "cookie_secret": generate_cookie_secret(),
        "trigger_key_hash": existing.get("trigger_key_hash"),
        "trigger_key_prefix": existing.get("trigger_key_prefix"),
        "updated_at": _now_iso(),
    }
    write_auth_file(path, payload)
    print(f"Admin password cleared and active sessions invalidated ({path}).")
    print("The running server will hot-reload automatically without restart.")
    return 0


def cmd_set_password(path: Path, password: Optional[str]) -> int:
    if password is None:
        p1 = getpass.getpass("New admin password (8-128 chars): ")
        p2 = getpass.getpass("Confirm admin password: ")
        if p1 != p2:
            print("Error: passwords do not match.", file=sys.stderr)
            return 1
        password = p1

    try:
        validated = validate_password(password)
    except AuthError as exc:
        print(f"Error: {exc.message}", file=sys.stderr)
        return 1

    existing = _load_existing(path)
    payload = {
        "version": AUTH_FILE_VERSION,
        "admin_password_hash": hash_secret(validated),
        "cookie_secret": generate_cookie_secret(),
        "trigger_key_hash": existing.get("trigger_key_hash"),
        "trigger_key_prefix": existing.get("trigger_key_prefix"),
        "updated_at": _now_iso(),
    }
    write_auth_file(path, payload)
    print(f"Admin password updated and previous sessions invalidated ({path}).")
    print("The running server will hot-reload automatically without restart.")
    return 0


def cmd_status(path: Path) -> int:
    cfg = Config.from_env()
    exists = path.exists()
    data = _load_existing(path) if exists else {}
    pw_configured = bool(data.get("admin_password_hash"))
    tk_configured = bool(data.get("trigger_key_hash"))
    tk_prefix = data.get("trigger_key_prefix") if tk_configured else None
    updated_at = data.get("updated_at")
    env_admin = bool((cfg.admin_token or "").strip())
    env_trigger = bool((cfg.trigger_token or "").strip())

    if pw_configured:
        mode = "password"
    elif env_admin:
        mode = "token"
    elif cfg.require_auth:
        mode = "setup_required"
    elif env_trigger:
        mode = "token"
    else:
        mode = "open"

    print(f"auth_file: {path}")
    print(f"file_exists: {exists}")
    print(f"auth_mode: {mode}")
    print(f"password_configured: {pw_configured}")
    print(f"trigger_key_configured: {tk_configured}")
    if tk_prefix:
        print(f"trigger_key_prefix: {tk_prefix}")
    print(f"env_admin_token_active: {env_admin}")
    print(f"env_trigger_token_active: {env_trigger}")
    print(f"require_auth: {bool(cfg.require_auth)}")
    if updated_at:
        print(f"updated_at: {updated_at}")
    return 0


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m backend.auth_cli",
        description="Manage persistent admin password authentication for rebot-teleop-interact.",
    )
    parser.add_argument(
        "--recordings-dir",
        default=None,
        help="Override recordings directory (defaults to REBOT_RECORDINGS_DIR or ./recordings).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("reset", help="Clear admin password and invalidate all browser sessions.")

    p_set = sub.add_parser("set-password", help="Set or overwrite the admin password.")
    p_set.add_argument(
        "--password",
        default=None,
        help="Admin password (if omitted, prompts interactively via getpass).",
    )

    sub.add_parser("status", help="Show auth file path and configuration status (no secrets).")

    args = parser.parse_args(argv)
    path = _auth_file_path(args.recordings_dir)

    if args.command == "reset":
        return cmd_reset(path)
    if args.command == "set-password":
        return cmd_set_password(path, args.password)
    if args.command == "status":
        return cmd_status(path)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
