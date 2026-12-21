"""Report stale Majestic side feeds independently of the core outage."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

if __package__:
    from .majestic_auctions import AUCTIONS_FILE_NAME, validated_auctions_capture
    from .majestic_family import read_capture_envelope
    from .majestic_family_members import MEMBERS_FILE_NAME, validated_members_capture
    from .majestic_family_ranks import RANKS_FILE_NAME, RANKS_STALE_AFTER, validated_ranks_capture
    from .majestic_watchdog import (
        DiscordDM, Incident, Settings, State, _MAX_RECOVERY_FOLLOW_UPS, _NONCE, _UNKNOWN_OUTAGE_CONSOLE_DELAY,
        _decode_state, _deliver_incident, _nonnegative, _observe, _read_state, _save,
    )
else:
    from majestic_auctions import AUCTIONS_FILE_NAME, validated_auctions_capture
    from majestic_family import read_capture_envelope
    from majestic_family_members import MEMBERS_FILE_NAME, validated_members_capture
    from majestic_family_ranks import RANKS_FILE_NAME, RANKS_STALE_AFTER, validated_ranks_capture
    from majestic_watchdog import (
        DiscordDM, Incident, Settings, State, _MAX_RECOVERY_FOLLOW_UPS, _NONCE, _UNKNOWN_OUTAGE_CONSOLE_DELAY,
        _decode_state, _deliver_incident, _nonnegative, _observe, _read_state, _save,
    )


# Presence and auctions are scheduled about every 80 seconds. Leave time for
# primary collection and several attempts before opening a partial incident.
_SHORT_FEED_AGE = timedelta(minutes=5)
_CONTINUOUS_GRACE = 180
_MAX_CHECK_GAP = 150
_FEEDS = (
    (MEMBERS_FILE_NAME, "Состав семьи", _SHORT_FEED_AGE, validated_members_capture),
    (RANKS_FILE_NAME, "Ранги семьи", RANKS_STALE_AFTER, validated_ranks_capture),
    (AUCTIONS_FILE_NAME, "Аукционы", _SHORT_FEED_AGE, validated_auctions_capture),
)
_FEED_NAMES = frozenset(filename for filename, _, _, _ in _FEEDS)
_FEED_LABELS = {filename: label for filename, label, _, _ in _FEEDS}


@dataclass(frozen=True, slots=True)
class FeedFailure:
    message: str
    stale_since: int | None = None


@dataclass(frozen=True, slots=True)
class ReportedOutage:
    nonce: str
    first_failure: int
    feeds: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class SupplementalState(State):
    last_capture: int = 0  # Time of the last partial-source check.
    failures: dict[str, int] | None = None  # First failing check per feed. None identifies a legacy record.
    completed: tuple[str, ...] = ()
    batch: tuple[str, ...] = ()
    reported: tuple[ReportedOutage, ...] = ()
    recovery_feeds: dict[str, tuple[str, ...]] | None = None


def _feed_names(value: object) -> tuple[str, ...]:
    if (not isinstance(value, list) or not 1 <= len(value) <= len(_FEED_NAMES)
            or any(not isinstance(feed, str) or feed not in _FEED_NAMES for feed in value)
            or len(set(value)) != len(value)):
        raise ValueError("invalid supplemental recovery feeds")
    return tuple(value)


def _load_supplemental(path: Path) -> SupplementalState:
    record = _read_state(path)
    state = _decode_state(record)
    failures = record.get("failures")
    if failures is None and "failures" not in record:
        return SupplementalState(last_capture=state.last_capture, incident=state.incident)
    completed = record.get("completed")
    batch = record.get("batch")
    if (
        not isinstance(failures, dict) or not failures.keys() <= _FEED_NAMES
        or any(not _nonnegative(value) or value > state.last_capture for value in failures.values())
        or any(not isinstance(names, list) or len(names) > len(_FEED_NAMES)
               or any(not isinstance(name, str) or name not in failures for name in names)
               or len(set(names)) != len(names) for names in (completed, batch))
        or set(completed).intersection(batch)
        or bool(batch) and state.incident is None
        or not batch and state.incident and (state.incident.terminal or state.incident.uncertain_since)
    ):
        raise ValueError("invalid supplemental watchdog state")
    reported = record.get("reported", [])
    if not isinstance(reported, list) or len(reported) > len(_FEED_NAMES):
        raise ValueError("invalid supplemental reported outages")
    active = []
    for outage in reported:
        if (not isinstance(outage, dict) or not isinstance(outage.get("nonce"), str)
                or not _NONCE.fullmatch(outage["nonce"]) or not _nonnegative(outage.get("first_failure"))
                or not 0 < outage["first_failure"] <= state.last_capture):
            raise ValueError("invalid supplemental reported outage")
        active.append(ReportedOutage(outage["nonce"], outage["first_failure"], _feed_names(outage.get("feeds"))))
    recovery_feeds = record.get("recovery_feeds")
    if recovery_feeds is not None:
        if (not isinstance(recovery_feeds, dict) or len(recovery_feeds) > _MAX_RECOVERY_FOLLOW_UPS
                or any(not _NONCE.fullmatch(nonce) for nonce in recovery_feeds)
                or any(notice.nonce not in recovery_feeds for notice in state.recovery_follow_ups)):
            raise ValueError("invalid supplemental recovery confirmations")
        recovery_feeds = {nonce: _feed_names(feeds) for nonce, feeds in recovery_feeds.items()}
    elif state.recovery_follow_ups:
        raise ValueError("missing supplemental recovery feeds")
    return SupplementalState(last_capture=state.last_capture, incident=state.incident,
                             failures=failures, completed=tuple(completed), batch=tuple(batch),
                             reported=tuple(active), recovery_feeds=recovery_feeds,
                             recovery_follow_ups=state.recovery_follow_ups)


def _degraded_feeds(snapshot: Path, now: datetime) -> dict[str, FeedFailure]:
    degraded = {}
    moscow = ZoneInfo("Europe/Moscow")
    for filename, label, max_age, validate in _FEEDS:
        try:
            capture, observed = validate(read_capture_envelope(snapshot.with_name(filename)), now=now)
        except (OSError, UnicodeError, ValueError, RecursionError):
            degraded[filename] = FeedFailure(f"{label} — нет подтверждённой выгрузки.")
            continue
        if observed > now or not capture["capture"]["data"]["complete"]:
            degraded[filename] = FeedFailure(f"{label} — нет подтверждённой полной выгрузки.")
        elif now - observed > max_age:
            stamp = observed.astimezone(moscow)
            degraded[filename] = FeedFailure(
                f"{label} — последняя подтверждённая выгрузка {stamp:%d.%m.%Y %H:%M} МСК.",
                int((observed + max_age).timestamp()),
            )
    return degraded


def _reconcile_feeds(
    state: SupplementalState, degraded: dict[str, FeedFailure], timestamp: int, *, grace: int,
) -> SupplementalState:
    if not degraded:
        return replace(state, last_capture=timestamp if state.reported else 0, incident=None,
                       failures={}, completed=(), batch=())

    incident = state.incident
    failures = state.failures or {}
    completed = set(state.completed).intersection(degraded)
    completed.update(feed for outage in state.reported for feed in outage.feeds if feed in degraded)
    batch = tuple(feed for feed in state.batch if feed in degraded)
    if state.failures is None and incident:
        # Legacy states lack coverage. Carry forward feeds that could already
        # have been named, while giving provably newer failures their own grace.
        batch = tuple(feed for feed, failure in degraded.items()
                      if failure.stale_since is None or failure.stale_since <= state.last_capture)
        failures = dict.fromkeys(batch, incident.first_failure)

    if incident and incident.terminal:
        completed.update(batch)
        incident = None
        batch = ()

    interrupted = timestamp - state.last_capture > _MAX_CHECK_GAP
    uncertain = bool(incident and incident.uncertain_since)
    failures = {
        feed: (timestamp if interrupted and feed not in completed and not (uncertain and feed in batch)
               else failures.get(feed, timestamp))
        for feed in degraded
    }
    eligible = tuple(feed for feed, first_failed in failures.items()
                     if feed not in completed and timestamp - first_failed >= grace)

    if not uncertain:
        batch = eligible
    if uncertain and not batch:
        incident = None
    elif batch and incident is None:
        incident = Incident(secrets.token_hex(10), min(failures[feed] for feed in batch))

    return replace(state, last_capture=timestamp, incident=incident, failures=failures,
                   completed=tuple(feed for feed in degraded if feed in completed), batch=batch)


def _track_recoveries(state: SupplementalState, degraded: dict[str, FeedFailure], timestamp: int) -> SupplementalState:
    reported = list(state.reported)
    incident = state.incident
    if incident and incident.terminal in {"delivered", "unconfirmed"} and state.batch:
        reported.append(ReportedOutage(incident.nonce, incident.first_failure, state.batch))

    pending = list(state.recovery_follow_ups)
    feeds = state.recovery_feeds or {}
    recovery_feeds = {notice.nonce: feeds[notice.nonce] for notice in pending}
    unresolved = []
    for outage in reported:
        if (degraded.keys() & set(outage.feeds) or len(pending) >= _MAX_RECOVERY_FOLLOW_UPS
                or any(notice.outage_after == outage.first_failure for notice in pending)):
            unresolved.append(outage)
            continue
        nonce = sha256(f"majestic-supplemental-recovery:{outage.nonce}".encode("ascii")).hexdigest()[:20]
        pending.append(Incident(nonce, outage.first_failure, recovered_at=timestamp, outage_after=outage.first_failure))
        recovery_feeds[nonce] = outage.feeds
    return replace(state, reported=tuple(unresolved), recovery_follow_ups=tuple(pending),
                   recovery_feeds=recovery_feeds or None)


def check_supplemental(settings: Settings, path: Path, *, now: datetime, discord: DiscordDM) -> str:
    """Use a distinct state file under the caller's existing watchdog lock."""
    started = monotonic()
    state = _load_supplemental(path)

    degraded: dict[str, FeedFailure] = {}
    grace = _UNKNOWN_OUTAGE_CONSOLE_DELAY if settings.verify_recovery else _CONTINUOUS_GRACE

    def observe(current: datetime) -> tuple[State, int, str | None, str]:
        nonlocal state
        nonlocal degraded
        timestamp = int(current.timestamp())
        if not _observe(settings.snapshot, current)[0]:
            return state, timestamp, "core_unavailable", ""

        degraded = _degraded_feeds(settings.snapshot, current)
        updated = _track_recoveries(state, degraded, timestamp) if settings.verify_recovery else state
        updated = _reconcile_feeds(updated, degraded, timestamp, grace=grace)
        if updated != state:
            _save(path, updated)
            state = updated
        if not degraded:
            return state, timestamp, "healthy", ""
        if not state.batch:
            return state, timestamp, "waiting", ""
        message = ("**GOD Dynasty · Часть данных Majestic задерживается**\n"
                   + "\n".join(degraded[feed].message for feed in state.batch)
                   + "\nФинансы и журнал обновляются. Ранее сохранённые данные доступны.")
        if settings.verify_recovery and settings.recovery_url:
            message += f"\n[Проверьте сбор данных в консоли Majestic]({settings.recovery_url})."
        return state, timestamp, None, message

    _, timestamp, result, _ = observe(now)
    if result == "core_unavailable":
        return result
    active = state.incident
    alert_due = result is None and active is not None and timestamp >= active.retry_at
    feeds = state.recovery_feeds or {}
    follow_up = None if alert_due else next((
        notice for notice in state.recovery_follow_ups
        if settings.verify_recovery and timestamp >= notice.retry_at and not (set(feeds[notice.nonce]) & degraded.keys())
    ), None)

    def recheck() -> tuple[State, int, str | None, str]:
        observed_state, checked_at, outcome, message = observe(now + timedelta(seconds=monotonic() - started))
        if follow_up is None:
            return observed_state, checked_at, outcome, message
        members = feeds[follow_up.nonce]
        if outcome == "core_unavailable" or set(members) & degraded.keys():
            return observed_state, checked_at, "waiting", ""
        restored = ", ".join(_FEED_LABELS[feed] for feed in members)
        return observed_state, checked_at, None, f"**GOD Dynasty · Источники Majestic восстановились**\n{restored}"

    if follow_up is not None:
        return _deliver_incident(path, state, timestamp, discord, recheck, follow_up=follow_up, supplemental=True)
    if result is not None:
        return result
    return _deliver_incident(path, state, timestamp, discord, recheck, supplemental=True)
