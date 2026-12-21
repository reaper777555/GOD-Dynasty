"""Drain the isolated Majestic history spool without granting the browser database access."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

from .majestic_family import MAX_SNAPSHOT_BYTES
from .majestic_history_runtime import HistoryRuntime


_CHUNK_NAME = re.compile(r"([a-z0-9-]{8,32})\.(journal|money)\.([0-9]{2,5})\.json")
_MAX_SCAN = 4096
_MAX_DRAIN = 8
_DRAIN_BUDGET_SECONDS = 50  # The systemd oneshot has a 60-second deadline.
_IMPORT_TIMEOUT_SECONDS = 25
_REJECTED = {"status": "rejected", "imported_rows": 0, "load_more_available": False}
_IMPORT_CODE = """
import runpy
import sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module("god_dynasty.majestic_history", run_name="__main__")
"""


@dataclass(frozen=True, slots=True)
class PendingChunk:
    name: str
    job: str
    section: str
    depth: int
    info: os.stat_result


def _parse_filename(name: str) -> tuple[str, str, int] | None:
    match = _CHUNK_NAME.fullmatch(name)
    if match is None:
        return None
    job, section, raw_depth = match.groups()
    depth = int(raw_depth)
    return (job, section, depth) if raw_depth == f"{depth:02d}" else None


def _directory(stack: ExitStack, path: Path | str, *, parent: int | None, uid: int, gid: int, mode: int) -> int:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, descriptor)
    info = os.fstat(descriptor)
    if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (uid, gid, mode):
        raise PermissionError("unexpected history directory permissions")
    return descriptor


def _scan(directory: int) -> tuple[list[PendingChunk], bool]:
    chunks = []
    oldest_by_job: dict[str, int] = {}
    limited = False
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries, start=1):
            if index > _MAX_SCAN:
                limited = True
                break
            parsed = _parse_filename(entry.name)
            if parsed is None:
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                continue
            job, section, depth = parsed
            chunks.append(PendingChunk(entry.name, job, section, depth, info))
            oldest_by_job[job] = min(info.st_mtime_ns, oldest_by_job.get(job, info.st_mtime_ns))
    chunks.sort(key=lambda chunk: (oldest_by_job[chunk.job], chunk.job, chunk.depth, chunk.section))
    return chunks, limited


def _identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _valid_file(info: os.stat_result, *, publisher: int, reader_group: int) -> bool:
    return (
        stat.S_ISREG(info.st_mode) and info.st_uid == publisher and info.st_gid == reader_group
        and stat.S_IMODE(info.st_mode) == 0o640 and info.st_nlink == 1
        and 0 < info.st_size <= MAX_SNAPSHOT_BYTES
    )


def _import_chunk(
    chunk: PendingChunk, body: bytes, *, uid: int, gid: int, environment: dict[str, str],
    timeout: float = _IMPORT_TIMEOUT_SECONDS,
) -> dict | None:
    backend = Path(__file__).resolve().parent.parent
    try:
        process = subprocess.run(
            [sys.executable, "-I", "-B", "-c", _IMPORT_CODE, str(backend), "--import-stdin", chunk.name],
            input=body, capture_output=True, timeout=timeout, env=environment,
            user=uid, group=gid, extra_groups=[], umask=0o077,
        )
    except subprocess.TimeoutExpired:
        return None
    if process.returncode != 0 or len(process.stdout) > 1024:
        return None
    try:
        result = json.loads(process.stdout)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(result, dict) or result.keys() != _REJECTED.keys()
        or result["status"] not in ("imported", "anchor_unavailable", "rejected")
        or type(result["imported_rows"]) is not int or not 0 <= result["imported_rows"] <= 1000
        or type(result["load_more_available"]) is not bool
    ):
        return None
    return result


def _acknowledge(directory: int, chunk: PendingChunk, result: dict) -> None:
    record = {
        "schema_version": 1, "job_id": chunk.job, "section": chunk.section, "depth": chunk.depth, **result,
    }
    payload = json.dumps(record, separators=(",", ":")).encode("ascii")
    temporary = f".ack-{uuid4().hex}"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as target:
            target.write(payload)
            target.flush()
            os.fchmod(target.fileno(), 0o640)
            os.fsync(target.fileno())
        try:
            os.stat(chunk.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            os.rename(temporary, chunk.name, src_dir_fd=directory, dst_dir_fd=directory)
            os.fsync(directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def _finish(
    history: int, acknowledgments: int, quarantine: int, chunk: PendingChunk, result: dict, *, retain: bool = True,
) -> bool:
    try:
        current = os.stat(chunk.name, dir_fd=history, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if _identity(current) != _identity(chunk.info):
        return False
    _acknowledge(acknowledgments, chunk, result)
    moved = f"{uuid4().hex}.{chunk.name}"
    os.rename(chunk.name, moved, src_dir_fd=history, dst_dir_fd=quarantine)
    retired = os.stat(moved, dir_fd=quarantine, follow_symlinks=False)
    if _identity(retired) != _identity(chunk.info):
        # Preserve any replacement that raced the name check in the private quarantine.
        return False
    if result["status"] == "imported" or not retain:
        os.unlink(moved, dir_fd=quarantine)
    os.fsync(history)
    os.fsync(quarantine)
    return True


def drain_history() -> dict:
    import fcntl
    from .majestic_history_runtime import service_account

    from .majestic_gap_recovery import GapRecovery, _JOB_ID, _JOB_NAME, _remove

    deadline = monotonic() + _DRAIN_BUDGET_SECONDS
    if os.geteuid() != 0:
        raise PermissionError("history drain requires its privileged filesystem helper")
    app = service_account("GOD_HISTORY_APP_USER")
    settings = HistoryRuntime.from_app_file(app.pw_uid)
    worker_environment = settings.worker_environment()
    capture = settings.majestic_family_snapshot_path
    if capture is None or not capture.is_absolute() or capture.name != "current.json":
        raise ValueError("history spool is not configured")
    spool = capture.parent
    if spool.resolve(strict=True) != spool:
        raise ValueError("history spool must not pass through symbolic links")
    publisher = service_account("GOD_HISTORY_PUBLISHER_USER")
    if publisher.pw_uid == app.pw_uid:
        raise PermissionError("history publisher and reader require separate identities")
    totals = {"imported": 0, "imported_rows": 0, "anchor_unavailable": 0, "rejected": 0, "deferred": 0}
    with ExitStack() as stack:
        parent = _directory(stack, spool, parent=None, uid=publisher.pw_uid, gid=app.pw_gid, mode=0o2750)
        history = _directory(stack, "history", parent=parent, uid=publisher.pw_uid, gid=app.pw_gid, mode=0o2750)
        acknowledgments = _directory(stack, "history-acks", parent=parent, uid=0, gid=publisher.pw_gid, mode=0o2750)
        try:
            os.mkdir("quarantine", 0o700, dir_fd=acknowledgments)
        except FileExistsError:
            pass
        quarantine = _directory(stack, "quarantine", parent=acknowledgments, uid=0, gid=publisher.pw_gid, mode=0o2700)
        lock = os.open(".drain.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600,
                       dir_fd=acknowledgments)
        stack.callback(os.close, lock)
        info = os.fstat(lock)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
            raise PermissionError("unexpected history drain lock permissions")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**totals, "busy": True, "more_pending": True}

        recovery = None
        auto_enabled = os.environ.get("GOD_MAJESTIC_AUTO_GAP_RECOVERY") == "1"
        if auto_enabled:
            try:
                try:
                    os.mkdir(".recovery", 0o700, dir_fd=acknowledgments)
                except FileExistsError:
                    pass
                private = _directory(stack, ".recovery", parent=acknowledgments, uid=0, gid=publisher.pw_gid, mode=0o2700)
                configured = GapRecovery(settings, acknowledgments, private, uid=app.pw_uid, gid=app.pw_gid,
                                         deadline=deadline)
                configured.prepare(datetime.now(UTC))
                recovery = configured
            except (OSError, ValueError, RecursionError, subprocess.TimeoutExpired):
                logging.getLogger(__name__).warning("Majestic live gap recovery deferred")
                _remove(acknowledgments, _JOB_NAME)
        else:
            _remove(acknowledgments, _JOB_NAME)
            try:
                private = _directory(stack, ".recovery", parent=acknowledgments, uid=0,
                                     gid=publisher.pw_gid, mode=0o2700)
            except FileNotFoundError:
                pass
            else:
                recovery = GapRecovery(settings, acknowledgments, private, uid=app.pw_uid, gid=app.pw_gid)

        pending, limited = _scan(history)
        if recovery is None:
            pending = [chunk for chunk in pending if not _JOB_ID.fullmatch(chunk.job)]
        attempted = 0
        deferred_sections: set[tuple[str, str]] = set()
        for chunk in pending:
            if attempted >= _MAX_DRAIN or monotonic() >= deadline:
                break
            section = (chunk.job, chunk.section)
            if section in deferred_sections:
                continue
            attempted += 1
            done = False
            try:
                if _valid_file(chunk.info, publisher=publisher.pw_uid, reader_group=app.pw_gid):
                    fd = os.open(chunk.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=history)
                    with os.fdopen(fd, "rb") as stream:
                        opened = os.fstat(stream.fileno())
                        if _identity(opened) == _identity(chunk.info) and _valid_file(
                            opened, publisher=publisher.pw_uid, reader_group=app.pw_gid,
                        ):
                            body = stream.read(MAX_SNAPSHOT_BYTES + 1)
                            result = recovery.stage(chunk.job, chunk.section, chunk.depth, body, datetime.now(UTC)) if recovery else None
                            auto = result is not None
                            remaining = deadline - monotonic()
                            if result is None and remaining > 0:
                                result = _import_chunk(chunk, body, uid=app.pw_uid, gid=app.pw_gid,
                                                       environment=worker_environment,
                                                       timeout=min(_IMPORT_TIMEOUT_SECONDS, remaining))
                            done = result is not None and _finish(history, acknowledgments, quarantine, chunk, result, retain=not auto)
                else:
                    result = _REJECTED
                    done = _finish(history, acknowledgments, quarantine, chunk, result)
            except (OSError, ValueError, RecursionError):
                done = False
            if not done:
                totals["deferred"] += 1
                deferred_sections.add(section)
                continue
            totals[result["status"]] += 1
            totals["imported_rows"] += result["imported_rows"]
        if recovery is not None and monotonic() < deadline:
            recovery.prune()
    return {**totals, "busy": False, "more_pending": limited or len(pending) > attempted or bool(totals["deferred"])}
