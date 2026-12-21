"""Read-only capture health check with private outage and recovery updates."""

from __future__ import annotations

if __package__:
    from .community_settings import PUBLIC_ORIGIN, STATE_ROOT
else:
    from community_settings import PUBLIC_ORIGIN, STATE_ROOT

import json
import logging
import os
import re
import secrets
import stat
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from http.client import HTTPException
from pathlib import Path
from time import monotonic
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
from zoneinfo import ZoneInfo

if __package__:
    from .majestic_family import SNAPSHOT_STALE_AFTER, read_capture_envelope, validated_snapshot
    from .majestic_family_members import MEMBERS_FILE_NAME, validated_members_capture
else:
    from majestic_family import SNAPSHOT_STALE_AFTER, read_capture_envelope, validated_snapshot
    from majestic_family_members import MEMBERS_FILE_NAME, validated_members_capture


LOG = logging.getLogger(__name__)
_GOD_GUILD_ID = os.getenv("GOD_GUILD_ID", "").strip()
_SNOWFLAKE = re.compile(r"[1-9]\d{16,19}\Z")
_NONCE = re.compile(r"[0-9a-f]{20}\Z")
_DEBOUNCE = 50
_NONCE_RETRY_WINDOW = 120
_RECOVERY_EVIDENCE_WINDOW = 31 * 60
# One history job can run four 90-minute attempts with 2, 5 and 15 minute backoffs.
_RECOVERY_FOLLOW_UP_WINDOW = 7 * 60 * 60
_MAX_RECOVERY_FOLLOW_UPS = 8
_FINAL_JOURNAL_COVERAGE = frozenset({"verified", "limited"})
_JOURNAL_COVERAGE = _FINAL_JOURNAL_COVERAGE | {"in_progress", "pending"}
_UNKNOWN_PRIMARY_STATUS_DELAY = 5 * 60
_UNKNOWN_OUTAGE_CONSOLE_DELAY = 15 * 60
_EGRESS_TIMEOUT = 7
_DISCORD_BODY_LIMIT = 16384
_RECIPIENT_REJECTIONS = {403: frozenset({50007, 50278}), 404: frozenset({10013})}
_TERMINAL_DM_STATUSES = frozenset({400, 401, 403, 404})
_STATE_DIRECTORY = STATE_ROOT / "majestic-watchdog"
_DISCORD_API = "https://discord.com/api/v10"
_RECOVERY_URL = PUBLIC_ORIGIN + "/staff/majestic-recovery"
_CONSOLE_LINK_LABEL = "[Открыть консоль Majestic ID]"
_RECOVERY_STATUS_UID = 0


def _owner_credentials() -> tuple[str, str]:
    if (os.getenv("GOD_DISCORD_ENABLED", "").strip().lower() not in {"1", "true", "yes", "on"}
            or os.getenv("GOD_SHADOW_MODE", "1").strip().lower() not in {"0", "false", "no", "off"}):
        raise ValueError("watchdog requires an explicitly enabled live bot")
    recipient = os.environ.get("GOD_MAJESTIC_WATCHDOG_RECIPIENT_ID", "")
    token = os.environ.get("GOD_DISCORD_TOKEN", "").strip()
    if (not _SNOWFLAKE.fullmatch(recipient) or not token or any(c.isspace() for c in token)
            or not _SNOWFLAKE.fullmatch(_GOD_GUILD_ID)):
        raise ValueError("watchdog owner configuration is invalid")
    return token, recipient


@dataclass(frozen=True, slots=True)
class Settings:
    snapshot: Path
    recipient: str
    token: str
    recovery_url: str | None = None
    recovery_status: Path | None = None
    verify_recovery: bool = False

    def __post_init__(self) -> None:
        if self.recovery_url not in {None, _RECOVERY_URL}:
            raise ValueError("watchdog recovery URL is invalid")
        if self.recovery_status is not None and not self.recovery_status.is_absolute():
            raise ValueError("watchdog recovery status path is invalid")

    @classmethod
    def from_environment(cls) -> Settings:
        snapshot = Path(os.environ.get("GOD_MAJESTIC_SNAPSHOT_PATH", ""))
        token, recipient = _owner_credentials()
        recovery_url = os.environ.get("GOD_MAJESTIC_RECOVERY_URL") or None
        recovery_status = os.environ.get("GOD_MAJESTIC_RECOVERY_STATUS_PATH") or None
        if not snapshot.is_absolute():
            raise ValueError("watchdog configuration is invalid")
        return cls(
            snapshot, recipient, token, recovery_url,
            Path(recovery_status) if recovery_status else None, bool(recovery_status),
        )

    def __repr__(self) -> str:
        return "Settings(snapshot=<private>, recipient=<private>, token=<private>)"


@dataclass(frozen=True, slots=True)
class Incident:
    nonce: str
    first_failure: int
    retry_at: int = 0
    uncertain_since: int = 0
    terminal: str | None = None
    recovered_at: int = 0
    outage_after: int | None = None
    login_required: bool = False
    console_offered: bool = False
    journal_coverage: str | None = None
    login_escalated: bool = False


@dataclass(frozen=True, slots=True)
class State:
    last_capture: int = 0
    incident: Incident | None = None
    recovery_follow_ups: tuple[Incident, ...] = ()
    last_outage_after: int = 0


def _nonnegative(value: object) -> bool:
    return type(value) is int and value >= 0


def _read_incident(row: object) -> Incident:
    if (
        not isinstance(row, dict) or not isinstance(row.get("nonce"), str) or not _NONCE.fullmatch(row["nonce"])
        or any(not _nonnegative(row.get(field)) for field in ("first_failure", "retry_at", "uncertain_since"))
        or not _nonnegative(row.get("recovered_at", 0))
        or row.get("outage_after") is not None and not _nonnegative(row["outage_after"])
        or row.get("terminal") not in (None, "delivered", "rejected", "unconfirmed")
        or not isinstance(row.get("login_required", False), bool)
        or not isinstance(row.get("console_offered", False), bool)
        or not isinstance(row.get("login_escalated", False), bool)
        or row.get("login_escalated") and (not row.get("login_required") or row.get("recovered_at"))
        or row.get("journal_coverage") is not None
        and (not isinstance(row["journal_coverage"], str) or row["journal_coverage"] not in _JOURNAL_COVERAGE)
    ):
        raise ValueError("invalid watchdog incident")
    return Incident(
        row["nonce"], row["first_failure"], row["retry_at"], row["uncertain_since"], row.get("terminal"),
        row.get("recovered_at", 0), row.get("outage_after"), row.get("login_required", False),
        row.get("console_offered", False), row.get("journal_coverage"),
        row.get("login_escalated", False),
    )


def _read_state(path: Path) -> dict:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except FileNotFoundError:
        return {"last_capture": 0}
    with os.fdopen(fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or (os.name != "nt" and stat.S_IMODE(metadata.st_mode) & ~0o600):
            raise ValueError("watchdog state permissions are invalid")
        raw = stream.read(4097)
    if len(raw) > 4096:
        raise ValueError("watchdog state exceeds size limit")
    state = json.loads(raw)
    if not isinstance(state, dict):
        raise ValueError("invalid watchdog state")
    return state


def _decode_state(state: dict) -> State:
    if not _nonnegative(state.get("last_capture")):
        raise ValueError("invalid watchdog state")
    last_outage_after = state.get("last_outage_after", 0)
    if not _nonnegative(last_outage_after) or last_outage_after > state["last_capture"]:
        raise ValueError("invalid watchdog outage anchor")
    row = state.get("incident")
    records = state.get("recovery_follow_ups", [])
    if not isinstance(records, list) or len(records) > _MAX_RECOVERY_FOLLOW_UPS:
        raise ValueError("invalid watchdog recovery follow-ups")
    follow_ups = tuple(_read_incident(record) for record in records)
    if (
        len({notice.outage_after for notice in follow_ups}) != len(follow_ups)
        or any(not notice.recovered_at or not notice.outage_after or notice.terminal is not None
               or notice.journal_coverage in {"pending", "in_progress"} for notice in follow_ups)
    ):
        raise ValueError("invalid watchdog recovery follow-ups")
    return State(state["last_capture"], _read_incident(row) if row is not None else None, follow_ups, last_outage_after)


def _load(path: Path) -> State:
    return _decode_state(_read_state(path))


def _save(path: Path, state: State) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix="incident-", delete=False) as staged:
        temporary = Path(staged.name)
        try:
            staged.write(json.dumps(asdict(state), separators=(",", ":")).encode("ascii"))
            staged.flush()
            os.fsync(staged.fileno())
        except Exception:
            staged.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
        if hasattr(os, "O_DIRECTORY"):
            directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def _observe(path: Path, now: datetime) -> tuple[bool, int]:
    try:
        verified = validated_snapshot(read_capture_envelope(path), now=now)
        observed_at = datetime.fromisoformat(verified["observed_at"])
    except (OSError, UnicodeError, ValueError, RecursionError):
        return False, 0
    return verified["status"] == "ready", int(observed_at.timestamp())


def _newer_members_observation(path: Path, now: datetime, after: int) -> datetime | None:
    if after <= 0:
        return None
    observed_at = _members_observation(path, now)
    if observed_at and now - SNAPSHOT_STALE_AFTER <= observed_at <= now and int(observed_at.timestamp()) > after:
        return observed_at
    return None


def _members_observation(path: Path, now: datetime) -> datetime | None:
    try:
        _, observed_at = validated_members_capture(read_capture_envelope(path.with_name(MEMBERS_FILE_NAME)), now=now)
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None
    return observed_at if observed_at <= now else None


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _dm_delivery_status(status: int, body: dict) -> int:
    codes = _RECIPIENT_REJECTIONS.get(status)
    code = body.get("code")
    if codes is not None and (type(code) is not int or code not in codes):
        return 0
    return status


class DiscordDM:
    def __init__(self, token: str, recipient: str) -> None:
        self.token = token
        self.recipient = recipient
        self.acknowledged_console_offer: bool | None = None
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def _post(self, path: str, payload: dict) -> tuple[int, dict, int]:
        request = Request(
            _DISCORD_API + path, method="POST", data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Bot {self.token}", "Content-Type": "application/json",
                     "User-Agent": f"DiscordBot ({PUBLIC_ORIGIN}, 1.0)"},
        )
        delay = 60
        try:
            with self._opener.open(request, timeout=_EGRESS_TIMEOUT) as response:
                raw = response.read(_DISCORD_BODY_LIMIT + 1)
                status = response.status
        except HTTPError as error:
            with error:
                status = error.code
                try:
                    delay = int(float(error.headers.get("Retry-After", "60"))) + 1
                except (ValueError, OverflowError):
                    delay = 60
                try:
                    raw = error.read(_DISCORD_BODY_LIMIT + 1)
                except (URLError, OSError, TimeoutError, HTTPException):
                    raw = b""
        except (URLError, OSError, TimeoutError, HTTPException):
            return 0, {}, 60
        try:
            value = json.loads(raw) if len(raw) <= _DISCORD_BODY_LIMIT else {}
        except (UnicodeError, ValueError, RecursionError):
            value = {}
        return status, value if isinstance(value, dict) else {}, min(3600, max(60, delay))

    def channel(self) -> tuple[str | None, int, int]:
        status, body, delay = self._post("/users/@me/channels", {"recipient_id": self.recipient})
        recipients = body.get("recipients")
        channel_id = body.get("id")
        if (
            status == 200 and body.get("type") == 1 and isinstance(recipients, list) and len(recipients) == 1
            and isinstance(recipients[0], dict) and recipients[0].get("id") == self.recipient
            and isinstance(channel_id, str) and _SNOWFLAKE.fullmatch(channel_id)
        ):
            return channel_id, status, delay
        return None, _dm_delivery_status(status, body), delay

    def send(self, channel_id: str, text: str, nonce: str) -> tuple[int, int]:
        status, body, delay = self._post(f"/channels/{channel_id}/messages", {
            "content": text, "nonce": nonce, "enforce_nonce": True, "allowed_mentions": {"parse": []},
            "flags": 4,  # Discord SUPPRESS_EMBEDS
        })
        message_id = body.get("id")
        self.acknowledged_console_offer = None
        if 200 <= status < 300 and (not isinstance(message_id, str) or not _SNOWFLAKE.fullmatch(message_id)):
            return 0, delay
        if 200 <= status < 300 and isinstance(body.get("content"), str):
            # A nonce retry can return the earlier message. Keep only the template flag.
            self.acknowledged_console_offer = _CONSOLE_LINK_LABEL + "(" in body["content"]
        return _dm_delivery_status(status, body), delay


def _read_recovery_status(path: Path, outage_after: int, timestamp: int) -> str | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or (
                os.name != "nt" and (
                    metadata.st_uid != _RECOVERY_STATUS_UID
                    or stat.S_IMODE(metadata.st_mode) & ~0o640
                )
            ):
                return None
            raw = stream.read(1025)
        if len(raw) > 1024:
            return None
        status = json.loads(raw)
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None
    if (
        not isinstance(status, dict) or set(status) != {"schema_version", "outage_after", "verified_at", "journal_backfill"}
        or not _nonnegative(status["schema_version"]) or status["schema_version"] != 1
        or not _nonnegative(status["outage_after"]) or status["outage_after"] != outage_after
        or not _nonnegative(status["verified_at"]) or not outage_after < status["verified_at"] <= timestamp
        or status["journal_backfill"] not in ("in_progress", "verified", "limited")
    ):
        return None
    return status["journal_backfill"]


def _recovery_status(path: Path | None, outage_after: int | None, timestamp: int) -> str | None:
    if path is None or not path.name or not outage_after:
        return None
    receipt = path.with_name(f"{path.name}.outage-{outage_after}.json")
    coverage = _read_recovery_status(receipt, outage_after, timestamp)
    if coverage in _FINAL_JOURNAL_COVERAGE:
        return coverage
    return _read_recovery_status(path, outage_after, timestamp)


def _source_confirmations(snapshot: Path, now: datetime, moscow: ZoneInfo) -> str:
    try:
        sections = validated_snapshot(read_capture_envelope(snapshot), now=now)["sections"]
    except (OSError, UnicodeError, ValueError, RecursionError):
        sections = {}
    confirmations = []
    for section, label in (("money", "Финансы"), ("journal", "Журнал")):
        if observed := sections.get(section, {}).get("observed_at"):
            when = datetime.fromisoformat(observed).astimezone(moscow)
            confirmations.append(f"{label} · {when:%d.%m.%Y %H:%M} МСК")
    if members := _members_observation(snapshot, now):
        confirmations.append(f"Состав · {members.astimezone(moscow):%d.%m.%Y %H:%M} МСК")
    return "\n".join(confirmations)


def _message(settings: Settings, state: State, incident: Incident, now: datetime, *, follow_up: bool = False) -> str:
    moscow = ZoneInfo("Europe/Moscow")
    latest = "Последний подтверждённый снимок пока неизвестен."
    if state.last_capture:
        when = datetime.fromtimestamp(state.last_capture, moscow)
        latest = f"Последнее подтверждённое обновление — {when:%d.%m.%Y %H:%M} МСК."
    if settings.verify_recovery and not follow_up:
        confirmations = _source_confirmations(settings.snapshot, now, moscow)
        if confirmations:
            latest = f"{latest}\n{confirmations}"
    link = f"{_CONSOLE_LINK_LABEL}({settings.recovery_url})" if settings.recovery_url else ""
    status_link = f"\n[Проверить состояние Majestic]({settings.recovery_url})" if settings.recovery_url else ""
    if settings.verify_recovery and not incident.recovered_at:
        heading = "**GOD Dynasty · Данные Majestic обновляются с задержкой**"
        if incident.login_required:
            action = f" {link}." if link else ""
            return f"{heading}\n{latest}\nMajestic ID запросил повторный вход владельца.{action}"
        if incident.console_offered and link:
            return (
                f"{heading}\n{latest}\nАвтоматические попытки продолжаются. "
                f"Причина задержки пока неизвестна. {link}, чтобы проверить подключение."
            )
        return (f"{heading}\n{latest}\nПоказываем подтверждённые данные. "
                f"Сборщик повторяет попытки в фоне. Можно подождать.{status_link}")
    if not incident.recovered_at and (members := _newer_members_observation(settings.snapshot, now, state.last_capture)):
        last_members = members.astimezone(moscow)
        return (f"**GOD Dynasty · Финансы и журнал Majestic задерживаются**\n{latest}\n"
                f"Состав подтверждён в {last_members:%H:%M} МСК. Сборщик повторяет попытки в фоне. "
                f"Повторный вход сейчас не нужен.{status_link}")
    if not link:
        return f"GOD Dynasty: данные Majestic не обновляются. {latest} Проверь вкладку Majestic ID."
    if not incident.recovered_at:
        return (f"**GOD Dynasty · Данные Majestic перестали обновляться**\n{latest}\n"
                f"{link}. Если Majestic попросит войти, авторизуйся в консоли.")
    journal = {
        "in_progress": "Журнал за время перерыва ещё сверяется.",
        "verified": "Записи журнала за время перерыва сверены с источником.",
        "limited": "Сверка завершилась без подтверждения всех записей журнала за время перерыва.",
    }.get(incident.journal_coverage, "Покрытие журнала за время перерыва пока не подтверждено.")
    if follow_up:
        assert incident.outage_after is not None
        baseline = datetime.fromtimestamp(incident.outage_after, moscow)
        return (f"**GOD Dynasty · Сверка журнала Majestic завершена**\n"
                f"Последнее обновление перед перерывом — {baseline:%d.%m.%Y %H:%M} МСК.\n"
                f"{journal}{status_link}")
    return f"**GOD Dynasty · Данные Majestic снова поступают**\n{latest}\n{journal}{status_link}"


def _login_challenge_seen(snapshot: Path, *, timestamp: int, after: int) -> bool:
    for section in ("overview", "journal", "money"):
        path = (snapshot.parent / ".diagnostic-overview.json" if section == "overview"
                else snapshot.parent / "history" / f".diagnostic-{section}.json")
        try:
            record = read_capture_envelope(path)
            observed = datetime.fromisoformat(record["observed_at"])
            if observed.tzinfo is None:
                continue
            observed_at = int(observed.timestamp())
        except (OSError, UnicodeError, KeyError, TypeError, ValueError, RecursionError):
            continue
        if (
            type(record.get("schema_version")) is int and record["schema_version"] == 1
            and record.get("section") == section
            and (section != "overview" or set(record) == {"schema_version", "section", "code", "observed_at"})
            and record.get("code") == "sign_in_or_challenge"
            and max(after, timestamp - 120) <= observed_at <= timestamp
        ):
            return True
    return False


def _track_recovery_follow_up(state: State, settings: Settings, timestamp: int) -> State:
    incident = state.incident
    if (settings.verify_recovery or incident is None or not incident.recovered_at or not incident.outage_after
            or settings.recovery_status is None
            or timestamp - incident.recovered_at >= _RECOVERY_FOLLOW_UP_WINDOW
            or len(state.recovery_follow_ups) >= _MAX_RECOVERY_FOLLOW_UPS
            or any(notice.outage_after == incident.outage_after for notice in state.recovery_follow_ups)):
        return state
    coverage = incident.journal_coverage
    if coverage in _FINAL_JOURNAL_COVERAGE and (incident.terminal or incident.uncertain_since):
        return state
    if coverage is None and incident.terminal:
        # Old state did not record the text delivered for this incident.
        if _recovery_status(settings.recovery_status, incident.outage_after, timestamp) in _FINAL_JOURNAL_COVERAGE:
            return state
    nonce = sha256(f"majestic-journal-coverage:{incident.nonce}".encode("ascii")).hexdigest()[:20]
    notice = Incident(nonce, incident.first_failure, recovered_at=incident.recovered_at, outage_after=incident.outage_after,
                      journal_coverage=coverage if coverage in _FINAL_JOURNAL_COVERAGE else None)
    return replace(state, recovery_follow_ups=(*state.recovery_follow_ups, notice))


def _refresh_recovery_follow_ups(state: State, settings: Settings, timestamp: int) -> State:
    notices = []
    for notice in state.recovery_follow_ups:
        if timestamp - notice.recovered_at >= _RECOVERY_FOLLOW_UP_WINDOW:
            continue
        if notice.journal_coverage is None:
            coverage = _recovery_status(settings.recovery_status, notice.outage_after, timestamp)
            if coverage in _FINAL_JOURNAL_COVERAGE:
                notice = replace(notice, journal_coverage=coverage)
        notices.append(notice)
    return replace(state, recovery_follow_ups=tuple(notices))


def _reconcile(state: State, settings: Settings, healthy: bool, observed_at: int, timestamp: int) -> tuple[State, str | None]:
    last_capture = max(state.last_capture, observed_at)
    incident = state.incident
    incident_anchor = incident.outage_after if incident else None
    if incident_anchor is not None and state.last_outage_after < incident_anchor <= last_capture:
        # Keep the exact anchor available after the message and follow-up are cleared.
        state = replace(state, last_outage_after=incident_anchor)
    if healthy:
        if settings.recovery_url and incident and not incident.recovered_at and (
            incident.login_escalated or incident.terminal == "delivered"
            or (incident.uncertain_since and incident.terminal != "rejected")
        ):
            baseline = state.last_capture if incident.outage_after is None else incident.outage_after
            if observed_at <= baseline:
                return replace(state, last_capture=last_capture), "waiting"
            nonce = sha256(f"majestic-recovery:{incident.nonce}".encode("ascii")).hexdigest()[:20]
            coverage = _recovery_status(settings.recovery_status, baseline, timestamp)
            incident = Incident(nonce, incident.first_failure, recovered_at=timestamp, outage_after=baseline)
            pending = replace(state, last_capture=last_capture, incident=incident)
            if (
                settings.verify_recovery and baseline and coverage not in _FINAL_JOURNAL_COVERAGE
            ):
                return pending, "healthy"
            return replace(pending, incident=replace(incident, journal_coverage=coverage or "pending")), None
        if settings.recovery_url and incident and incident.recovered_at:
            if not incident.terminal:
                coverage = _recovery_status(settings.recovery_status, incident.outage_after, timestamp)
                if (
                    incident.journal_coverage is None and settings.verify_recovery and incident.outage_after
                    and timestamp - incident.recovered_at < _RECOVERY_EVIDENCE_WINDOW
                    and coverage not in _FINAL_JOURNAL_COVERAGE
                ):
                    return replace(state, last_capture=last_capture), "healthy"
                if incident.journal_coverage is None or (not incident.uncertain_since
                        and incident.journal_coverage not in _FINAL_JOURNAL_COVERAGE and coverage in _FINAL_JOURNAL_COVERAGE):
                    incident = replace(incident, journal_coverage=coverage or "pending")
                return replace(state, last_capture=last_capture, incident=incident), None
            state = _track_recovery_follow_up(state, settings, timestamp)
            # The history importer also witnesses the newest incident in this state.
            if (timestamp - incident.recovered_at < _RECOVERY_FOLLOW_UP_WINDOW
                    and any(notice.outage_after == incident.outage_after for notice in state.recovery_follow_ups)):
                return replace(state, last_capture=last_capture), "healthy"
        return replace(state, last_capture=last_capture, incident=None), "recovered" if incident and not incident.recovered_at else "healthy"
    if incident is None or incident.recovered_at:
        state = _track_recovery_follow_up(state, settings, timestamp)
        incident = Incident(secrets.token_hex(10), timestamp, outage_after=last_capture)
        return replace(state, last_capture=last_capture, incident=incident, last_outage_after=last_capture), "first_miss"
    if settings.verify_recovery:
        if not incident.login_required and _login_challenge_seen(
            settings.snapshot, timestamp=timestamp, after=incident.first_failure,
        ):
            if settings.recovery_url and (
                incident.terminal == "delivered" or incident.uncertain_since and incident.terminal != "rejected"
            ):
                # The earlier delay notice may have landed. Give the login action its own receipt.
                incident = replace(
                    incident, login_required=True, login_escalated=True, terminal=None, uncertain_since=0,
                    retry_at=0 if incident.terminal == "delivered" else incident.retry_at,
                )
            else:
                incident = replace(incident, login_required=True)
        if (settings.recovery_url and not incident.login_required and not incident.console_offered
                and timestamp - incident.first_failure >= _UNKNOWN_OUTAGE_CONSOLE_DELAY):
            incident = replace(incident, console_offered=True)
        status_due = settings.recovery_url and timestamp - incident.first_failure >= _UNKNOWN_PRIMARY_STATUS_DELAY
        if not (incident.login_required or incident.console_offered or status_due):
            return replace(state, last_capture=last_capture, incident=incident), "waiting"
    return replace(state, last_capture=last_capture, incident=incident), None


def _deliver_incident(
    path: Path, state: State, timestamp: int, discord: DiscordDM,
    recheck: Callable[[], tuple[State, int, str | None, str]],
    *, follow_up: Incident | None = None, supplemental: bool = False,
) -> str:
    def selected(current: State) -> Incident | None:
        if follow_up is None:
            return current.incident
        return next((notice for notice in current.recovery_follow_ups if notice.nonce == follow_up.nonce), None)

    def persist(updated: Incident) -> None:
        if follow_up is None:
            _save(path, replace(state, incident=updated))
            return
        current = state.incident
        if updated.terminal is not None:
            notices = tuple(notice for notice in state.recovery_follow_ups if notice.nonce != updated.nonce)
            if current and current.recovered_at and current.outage_after == updated.outage_after:
                current = None
        else:
            notices = tuple(updated if notice.nonce == updated.nonce else notice for notice in state.recovery_follow_ups)
        _save(path, replace(state, incident=current, recovery_follow_ups=notices))

    incident = selected(state)
    assert incident is not None
    if incident.terminal or (not incident.recovered_at and timestamp - incident.first_failure < _DEBOUNCE) or timestamp < incident.retry_at:
        return "waiting"
    if incident.uncertain_since and timestamp - incident.uncertain_since >= _NONCE_RETRY_WINDOW:
        persist(replace(incident, terminal="unconfirmed"))
        return "delivery_unconfirmed"

    def reject(updated: Incident) -> str:
        # A rejected retry cannot resolve whether an earlier POST was accepted.
        terminal = "unconfirmed" if incident.uncertain_since else "rejected"
        persist(replace(updated, terminal=terminal))
        return f"delivery_{terminal}"

    channel_id, status, delay = discord.channel()
    if channel_id is None:
        if status in _TERMINAL_DM_STATUSES:
            return reject(incident)
        persist(replace(incident, retry_at=timestamp + delay))
        return "retry"

    state, timestamp, result, message = recheck()
    if result is not None or selected(state) != incident:
        return result or "waiting"
    provisional = replace(incident, uncertain_since=incident.uncertain_since or timestamp, retry_at=timestamp + 60)
    persist(provisional)
    nonce = incident.nonce
    if incident.login_escalated:
        nonce = sha256(f"majestic-login:{nonce}".encode("ascii")).hexdigest()[:20]
    status, delay = discord.send(channel_id, message, nonce)
    if 200 <= status < 300:
        persist(replace(provisional, terminal="delivered"))
        result = "recovery_delivered" if incident.recovered_at else "delivered"
        if supplemental:
            notice = "supplemental_recovery" if incident.recovered_at else "supplemental_delay"
        elif follow_up is not None:
            notice = "journal_follow_up"
        elif incident.recovered_at:
            notice = "recovery"
        elif incident.login_required:
            notice = "login_required"
        else:
            offered = getattr(discord, "acknowledged_console_offer", None)
            if offered is None:
                # When a previous send was ambiguous and its content is unavailable,
                # the delivery proves a delay alert, but not that it included the console.
                offered = not incident.uncertain_since and _CONSOLE_LINK_LABEL + "(" in message
            notice = "console_offered" if offered else "delay"
        LOG.info("Majestic %s: %s notice=%s", "supplemental alert" if supplemental else "watchdog", result, notice)
        return result
    if status in _TERMINAL_DM_STATUSES:
        return reject(provisional)
    if status == 429:
        persist(replace(incident, retry_at=timestamp + delay))
    return "retry"


def check(settings: Settings, path: Path, *, now: datetime, discord: DiscordDM) -> str:
    started = monotonic()
    state = _load(path)

    def observe(current: datetime) -> tuple[int, str | None]:
        nonlocal state
        timestamp = int(current.timestamp())
        healthy, observed_at = _observe(settings.snapshot, current)
        updated, result = _reconcile(state, settings, healthy, observed_at, timestamp)
        updated = _refresh_recovery_follow_ups(updated, settings, timestamp)
        if updated != state:
            _save(path, updated)
            state = updated
        return timestamp, result

    def recheck() -> tuple[State, int, str | None, str]:
        current = now + timedelta(seconds=monotonic() - started)
        timestamp, result = observe(current)
        if follow_up is None:
            incident = state.incident
        else:
            incident = next((notice for notice in state.recovery_follow_ups if notice.nonce == follow_up.nonce), None)
            result = None if incident else "waiting"
        message = _message(settings, state, incident, current, follow_up=follow_up is not None) if result is None and incident else ""
        return state, timestamp, result, message

    timestamp, result = observe(now)
    active = state.incident
    outage_due = (result is None and active is not None and not active.recovered_at and not active.terminal
                  and timestamp >= max(active.first_failure + _DEBOUNCE, active.retry_at))
    # Historical notices share the timer with the alert for a new outage.
    follow_up = None if outage_due or settings.verify_recovery else next((
        notice for notice in state.recovery_follow_ups
        if notice.journal_coverage in _FINAL_JOURNAL_COVERAGE and timestamp >= notice.retry_at
    ), None)
    if follow_up is not None:
        return _deliver_incident(path, state, timestamp, discord, recheck, follow_up=follow_up)
    if result is not None:
        return result
    return _deliver_incident(path, state, timestamp, discord, recheck)


def main() -> int:
    import fcntl

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    try:
        settings = Settings.from_environment()
        _STATE_DIRECTORY.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (_STATE_DIRECTORY / "lock").open("a", encoding="ascii") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return 0
            discord = DiscordDM(settings.token, settings.recipient)
            result = check(settings, _STATE_DIRECTORY / "state.json", now=datetime.now(UTC), discord=discord)
            if result == "healthy" and settings.recovery_url:
                if __package__:
                    from .majestic_supplemental_watchdog import check_supplemental
                else:
                    from majestic_supplemental_watchdog import check_supplemental

                supplemental = check_supplemental(settings, _STATE_DIRECTORY / "supplemental-state.json",
                                                    now=datetime.now(UTC), discord=discord)
                if supplemental in {"delivery_rejected", "delivery_unconfirmed"}:
                    LOG.error("Majestic supplemental alert could not be verified: %s", supplemental)
    except (OSError, ValueError, RecursionError, OverflowError):
        LOG.error("Majestic watchdog configuration or private state is unavailable")
        return 1
    if result in {"delivery_rejected", "delivery_unconfirmed"}:
        LOG.error("Majestic watchdog alert could not be verified: %s", result)
    elif result not in {"healthy", "waiting", "retry", "delivered", "recovery_delivered"}:
        LOG.info("Majestic watchdog: %s", result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
