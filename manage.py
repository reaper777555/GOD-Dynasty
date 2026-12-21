"""Start only this checkout. Load operator settings before importing web or Discord."""
from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import re
import secrets
import sys

ROOT = Path(__file__).resolve().parent
ENV = ROOT / ".env"


def initialize() -> None:
    template = (ROOT / ".env.example").read_text(encoding="utf-8")
    keys = {
        "GOD_SESSION_SECRET": secrets.token_urlsafe(48),
        "GOD_PII_ENCRYPTION_KEY": base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii"),
    }
    for key, value in keys.items():
        template, count = re.subn(rf"^{key}=$", f"{key}={value}", template, flags=re.MULTILINE)
        if count != 1:
            raise ValueError(f"Check the {key} line in .env.example")
    if ENV.is_symlink():
        raise ValueError(".env must be a regular file")
    try:
        fd = os.open(ENV, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        print(".env already exists. Existing keys were not changed.")
        return
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(template)
    print("Created .env with fresh local keys. Keep a private backup before storing data.")


def configure() -> None:
    if ENV.is_symlink() or not ENV.is_file():
        raise ValueError("Run python manage.py init first")
    if os.name == "posix" and ENV.stat().st_mode & 0o077:
        raise ValueError("Restrict .env to its owner with chmod 600 .env")
    values: dict[str, str] = {}
    for number, line in enumerate(ENV.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        if not sep or not re.fullmatch(r"GOD_[A-Z0-9_]+", key) or key in values or "\x00" in value:
            raise ValueError(f"Invalid or duplicate setting on line {number} of .env")
        values[key] = value.strip()
    # Do not silently attach a new checkout to another installation.
    for key in list(os.environ):
        if key.startswith("GOD_"):
            del os.environ[key]
    os.environ.update({k: v for k, v in values.items() if v})
    os.environ["GOD_GAME_SERVERS_URL"] = values.get("GOD_GAME_SERVERS_URL", "")
    os.environ["GOD_FRONTEND_DIST"] = str(ROOT / "frontend" / "dist")
    for key, default in {
        "GOD_DB_PATH": "data/god_dynasty.sqlite3",
        "GOD_UPLOAD_ROOT": "data/uploads",
        "GOD_STATE_ROOT": "data",
        "GOD_ANIMATION_MEDIA_DIR": "data/animations",
    }.items():
        path = Path(values.get(key) or default).resolve()
        if path.is_relative_to(ROOT / "frontend") or path.is_relative_to(ROOT / "backend"):
            raise ValueError(f"{key} must point outside source and public directories")
        os.environ[key] = str(path)
    if os.environ.get("GOD_WEB_HOST", "127.0.0.1") not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("Use a local reverse proxy with HTTPS. GOD_WEB_HOST must be loopback.")
    port = os.environ.get("GOD_WEB_PORT", "8787")
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ValueError("Invalid GOD_WEB_PORT")
    if Path(os.environ["GOD_DB_PATH"]).is_relative_to(Path(os.environ["GOD_UPLOAD_ROOT"])):
        raise ValueError("Keep the database separate from uploads")


def main() -> None:
    parser = argparse.ArgumentParser(description="GOD Dynasty community edition")
    parser.add_argument("command", choices=["init", "doctor", "web", "bot"])
    args = parser.parse_args()
    os.chdir(ROOT)
    if args.command == "init":
        initialize()
        return
    if sys.version_info < (3, 11):
        raise SystemExit("Use Python 3.11 or 3.12")
    configure()
    sys.path.insert(0, str(ROOT / "backend"))
    from god_dynasty.config import Settings
    from god_dynasty import bot, web

    settings = Settings.from_env()
    if args.command == "bot":
        if not settings.discord_enabled:
            raise ValueError("The bot is disabled. Read docs/discord.md before enabling it.")
        settings.database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        bot.main()
        return
    dist = Path(os.environ["GOD_FRONTEND_DIST"])
    required = ("index", "marketplace", "capture-map", "guides", "animations", "operations", "tradehelper")
    if not all((dist / (page + ".html")).is_file() for page in required):
        raise ValueError("Build frontend first. Run npm ci and npm run build inside frontend.")
    if args.command == "doctor":
        print("OK: configuration, local paths, dependencies and 7 frontend entry points")
        print("Discord:", "enabled" if settings.discord_enabled else "off")
        print("Shadow mode:", "on" if settings.shadow_mode else "off")
        print("No network calls or live account checks were made.")
        return
    settings.database_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    settings.upload_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    print("GOD web on loopback, port", os.environ.get("GOD_WEB_PORT", "8787"), flush=True)
    web.main()


if __name__ == "__main__":
    try:
        main()
    except ModuleNotFoundError as error:
        raise SystemExit("Missing Python dependency. Install backend/requirements.lock in the virtual environment.") from error
    except (ValueError, OSError) as error:
        raise SystemExit(f"Startup failed: {error}") from None
