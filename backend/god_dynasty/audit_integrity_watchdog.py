"""Send the GOD owner a private alert from the audit verifier's unit status."""

from __future__ import annotations

import re

if __package__:
    from .community_settings import STATE_ROOT
else:
    from community_settings import STATE_ROOT

import logging
import os
import secrets
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic

if __package__:
    from .majestic_watchdog import DiscordDM, Incident, State, _deliver_incident, _load, _owner_credentials, _save
else:
    from majestic_watchdog import DiscordDM, Incident, State, _deliver_incident, _load, _owner_credentials, _save


LOG = logging.getLogger(__name__)
_UNIT = os.getenv("GOD_AUDIT_UNIT", "").strip()
_STATE_DIRECTORY = STATE_ROOT / "audit-alert"
_MAX_PROOF_AGE_SECONDS = 600
_OWNER_ENVIRONMENT = (
    "GOD_DISCORD_TOKEN", "GOD_MAJESTIC_WATCHDOG_RECIPIENT_ID", "GOD_GUILD_ID",
    "GOD_AUDIT_UNIT", "GOD_STATE_ROOT", "GOD_PUBLIC_BASE_URL", "GOD_DISCORD_ENABLED", "GOD_SHADOW_MODE",
)
_FIELDS = ("Id", "LoadState", "ActiveState", "Result", "ExecMainCode", "ExecMainStatus", "ExecMainExitTimestampMonotonic")
_MESSAGES = {
    "failed": "Служба проверки целостности журнала завершилась ошибкой. Проверь состояние проверки на сервере.",
    "overdue": "Служба давно не подтверждала результат проверки журнала. Проверь таймер и состояние проверки на сервере.",
}


def _classify_unit(output: str, *, monotonic_seconds: float) -> str:
    properties: dict[str, str] = {}
    for line in output.splitlines():
        name, equal, value = line.partition("=")
        if not equal or name not in _FIELDS or name in properties:
            return "unavailable"
        properties[name] = value
    if properties.keys() != set(_FIELDS) or properties["Id"] != _UNIT or properties["LoadState"] != "loaded":
        return "unavailable"
    active = properties["ActiveState"]
    result = properties["Result"]
    if active == "failed" and result and result != "success":
        return "failed"
    if active in {"activating", "deactivating", "reloading"}:
        return "waiting"
    if active != "inactive" or result != "success":
        return "unavailable"
    finished_at = properties["ExecMainExitTimestampMonotonic"]
    if not (finished_at.isascii() and finished_at.isdecimal() and len(finished_at) <= 18):
        return "unavailable"
    finished = int(finished_at)
    elapsed = monotonic_seconds - finished / 1_000_000
    if elapsed < 0:
        return "unavailable"
    if finished == 0:
        return "overdue" if monotonic_seconds >= _MAX_PROOF_AGE_SECONDS else "waiting"
    if properties["ExecMainCode"] != "1" or properties["ExecMainStatus"] != "0":
        return "unavailable"
    return "overdue" if elapsed >= _MAX_PROOF_AGE_SECONDS else "healthy"


def _unit_health() -> str:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.@-]{0,112}\.service", _UNIT):
        return "unavailable"
    try:
        report = subprocess.run(
            ["/usr/bin/systemctl", "--system", "show", "--no-pager", *[f"--property={name}" for name in _FIELDS], _UNIT],
            env={"LC_ALL": "C"}, capture_output=True, text=True, timeout=2.5, check=True,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return "unavailable"
    return _classify_unit(report.stdout, monotonic_seconds=monotonic())


def check_audit(path: Path, *, now: datetime, discord: DiscordDM, observe: Callable[[], str] = _unit_health) -> str:
    started = monotonic()
    state = _load(path)

    def recheck() -> tuple[State, int, str | None, str]:
        nonlocal state
        health = observe()
        timestamp = int(now.timestamp() + monotonic() - started)
        if health == "healthy":
            if state.incident is not None:
                state = State()
                _save(path, state)
            return state, timestamp, "healthy", ""
        if health not in _MESSAGES:
            return state, timestamp, health, ""
        if state.incident is None:
            state = State(incident=Incident(secrets.token_hex(10), timestamp))
            _save(path, state)
            return state, timestamp, "first_miss", ""
        return state, timestamp, None, f"**GOD Dynasty · Проверка журнала**\n{_MESSAGES[health]}"

    state, timestamp, result, _ = recheck()
    if result is not None:
        return result
    return _deliver_incident(path, state, timestamp, discord, recheck)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    arguments = sys.argv[1:] if argv is None else argv
    if arguments == ["--service"]:
        # Retain only settings and credentials
        # needed by this notifier and keep their values out of process arguments.
        environment = {name: os.environ[name] for name in _OWNER_ENVIRONMENT if name in os.environ}
        os.execve(sys.executable, [sys.executable, "-E", "-s", "-B", str(Path(__file__).resolve())], environment)
    if arguments == ["--status-only"]:
        outcome = _unit_health()
        LOG.info("GOD audit verifier: %s", outcome)
        return 0 if outcome == "healthy" else 1
    if arguments:
        return 2

    import fcntl

    try:
        token, recipient = _owner_credentials()
        _STATE_DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (_STATE_DIRECTORY / "lock").open("a", encoding="ascii") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            outcome = check_audit(_STATE_DIRECTORY / "state.json", now=datetime.now(UTC), discord=DiscordDM(token, recipient))
    except (OSError, ValueError, RecursionError, OverflowError):
        LOG.error("GOD audit alert configuration or private state is unavailable")
        return 1
    if outcome in {"unavailable", "delivery_rejected", "delivery_unconfirmed"}:
        LOG.error("GOD audit alert: %s", outcome)
    elif outcome in {"first_miss", "delivered"}:
        LOG.info("GOD audit alert: %s", outcome)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
