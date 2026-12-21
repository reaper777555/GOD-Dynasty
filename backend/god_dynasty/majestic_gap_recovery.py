"""Resume verified Majestic journal coverage through the existing history spool."""

from __future__ import annotations

from .community_settings import STATE_ROOT

import asyncio
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from uuid import uuid4

from .db import Database
from .majestic_family import MAX_SNAPSHOT_BYTES, InvalidMajesticSnapshot, read_capture_envelope, validated_history_chunk, validated_snapshot
from .majestic_history_runtime import HistoryRuntime
from .majestic_journal import JOURNALS, MajesticJournalStore, _recent_repair_entries, _REPAIR_HEAD_MISMATCH, _same_repair_rows
from .security import PersonalDataCipher, PersonalDataError


_NATIVE_MANUAL_CONFIG = STATE_ROOT / "majestic/history.config.json"
_WATCHDOG_STATE = STATE_ROOT / "majestic-watchdog/state.json"
_JOB_NAME = ".recovery-job.json"
_STATE_NAME = "state.json"
_JOB_ID = re.compile(r"god-gap-[0-9a-f]{16}")
_JOB_CHUNK = re.compile(r"(god-gap-[0-9a-f]{16})\.(journal|money)\.[0-9]{2}\.json")
_MAX_PAGES = 20
_MAX_ATTEMPTS = 3
_MAX_AGE = timedelta(minutes=30)
_MAX_TOTAL_AGE = timedelta(minutes=90)
_RETRY_DELAYS = (timedelta(minutes=2), timedelta(minutes=5), timedelta(minutes=15))
_RECEIPT_RETENTION = timedelta(days=1)
_FINAL_COVERAGE = frozenset({"verified", "limited"})
_STATUS_KEYS = {"schema_version", "outage_after", "verified_at", "journal_backfill"}
_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
_ACKNOWLEDGED = {"status": "anchor_unavailable", "imported_rows": 0, "load_more_available": True}
_WORKER = """
import runpy
import sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module("god_dynasty.majestic_gap_recovery", run_name="__main__")
"""


def _read(directory: int | None, name: str | Path, *, uid: int, size: int, mode: int) -> bytes:
    with os.fdopen(os.open(name, _FLAGS, dir_fd=directory), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != mode
                or info.st_nlink != 1 or not 0 < info.st_size <= size):
            raise PermissionError("unsafe recovery file")
        body = stream.read(size + 1)
    if len(body) > size:
        raise ValueError("recovery file exceeds its limit")
    return body


def _write(directory: int, name: str, body: bytes, *, gid: int | None = None, mode: int = 0o600) -> None:
    temporary = f".recovery-{uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            if gid is not None:
                os.fchown(stream.fileno(), 0, gid)
            os.fchmod(stream.fileno(), mode)
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        _remove(directory, temporary)


def _remove(directory: int, name: str) -> None:
    try:
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass


def _json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _epoch(value: str) -> int:
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() != timedelta(0):
        raise ValueError("recovery checkpoint timestamp must be UTC")
    return int(stamp.timestamp())


@contextmanager
def _status_directory(path: Path, snapshot: Path):
    if path.parent != snapshot.parent:
        raise PermissionError("recovery status must use the existing private capture directory")
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield directory
    finally:
        os.close(directory)


def _read_status(directory: int, name: str) -> dict | None:
    try:
        value = json.loads(_read(directory, name, uid=0, size=1024, mode=0o640))
    except FileNotFoundError:
        return None
    if (isinstance(value, dict) and value.keys() == _STATUS_KEYS
            and type(value["schema_version"]) is int and value["schema_version"] == 1
            and type(value["outage_after"]) is int and type(value["verified_at"]) is int
            and 0 < value["outage_after"] < value["verified_at"]
            and value["journal_backfill"] in ("in_progress", "verified", "limited")):
        return value
    return None


def _receipt_name(status_name: str, baseline: int) -> str:
    return f"{status_name}.outage-{baseline}.json"


@dataclass(slots=True)
class RecoveryJob:
    job: str
    started: int
    attempt: int
    anchors: dict[str, str]
    finished: dict[str, str]
    outage_after: int | None
    retries: int = 0
    retry_after: int | None = None
    finished_at: int | None = None

    @property
    def sections(self) -> list[str]:
        return [section for section in JOURNALS if section in self.anchors and section not in self.finished]

    @classmethod
    def from_bytes(cls, body: bytes) -> RecoveryJob:
        value = json.loads(body)
        previous_fields = {"job", "started", "attempt", "anchors", "finished", "outage_after"}
        retry_fields = previous_fields | {"retries", "retry_after"}
        if not isinstance(value, dict) or set(value) not in (previous_fields, retry_fields, retry_fields | {"finished_at"}):
            raise ValueError("invalid recovery state")
        legacy = set(value) == previous_fields
        job = cls(**value)
        if (
            not isinstance(job.job, str) or not _JOB_ID.fullmatch(job.job) or type(job.started) is not int or job.started <= 0
            or type(job.attempt) is not int or not 1 <= job.attempt <= _MAX_ATTEMPTS
            or job.outage_after is not None and (type(job.outage_after) is not int or not 0 < job.outage_after < job.started)
            or not isinstance(job.anchors, dict) or not job.anchors or not set(job.anchors) <= set(JOURNALS)
            or not all(isinstance(value, str) and _epoch(value) > 0 for value in job.anchors.values())
            or not isinstance(job.finished, dict) or not set(job.finished) <= set(job.anchors)
            or not all(value in ("verified", "limited", "retryable") for value in job.finished.values())
            or type(job.retries) is not int or not 0 <= job.retries <= len(_RETRY_DELAYS)
            or ("retryable" in job.finished.values()) != (job.retry_after is not None)
            or job.retry_after is not None and (type(job.retry_after) is not int
                or job.retry_after <= job.started or job.retries >= len(_RETRY_DELAYS))
            or job.finished_at is not None and (type(job.finished_at) is not int or job.finished_at < job.started
                or job.sections or job.retry_after is not None)
        ):
            raise ValueError("invalid recovery state")
        if legacy and "limited" in job.finished.values():
            # Older jobs did not record whether a bound or a transport timeout ended their search.
            for section in job.finished:
                if job.finished[section] == "limited":
                    job.finished[section] = "retryable"
            job.retry_after = job.started + int((_MAX_AGE + _RETRY_DELAYS[0]).total_seconds())
        return job


def _witness(app_uid: int, anchors: dict[str, str], now: datetime) -> int | None:
    try:
        state = json.loads(_read(None, _WATCHDOG_STATE, uid=app_uid, size=4096, mode=0o600))
        if not isinstance(state, dict):
            return None
        incident = state.get("incident")
        follow_ups = state.get("recovery_follow_ups")
        historical = follow_ups if anchors and isinstance(follow_ups, list) else []
        matches = set()
        prior_observations = [_epoch(anchor) for anchor in anchors.values()]
        timestamp = int(now.timestamp())
        for record in (incident, *historical):
            if not isinstance(record, dict) or not re.fullmatch(r"[0-9a-f]{20}", str(record.get("nonce"))):
                continue
            baseline = record.get("outage_after")
            failure = record.get("first_failure")
            if record is incident:
                if baseline is None:
                    baseline = state.get("last_capture")
            else:
                recovered = record.get("recovered_at")
                if (type(recovered) is not int or type(failure) is not int or not failure <= recovered <= timestamp
                        or record.get("journal_coverage") is not None):
                    continue
            if (type(baseline) is int and type(failure) is int and 0 < baseline < failure <= timestamp
                    and all(0 <= baseline - observed <= 120 for observed in prior_observations)):
                matches.add(baseline)
        if len(matches) == 1:
            return matches.pop()
        if not matches and incident is None:
            baseline = state.get("last_outage_after")
            capture = state.get("last_capture")
            # Silent recovery clears the incident and retains its latest outage anchor.
            if (type(baseline) is int and type(capture) is int and 0 < baseline < capture <= timestamp
                    and timestamp - baseline < _RECEIPT_RETENTION.total_seconds()
                    and all(0 <= baseline - observed <= 120 for observed in prior_observations)):
                return baseline
    except (OSError, OverflowError, RecursionError, ValueError):
        pass
    return None


class GapRecovery:
    def __init__(
        self, settings: HistoryRuntime, acks: int, private: int, *, uid: int, gid: int, deadline: float | None = None,
    ) -> None:
        self.settings = settings
        self.acks = acks
        self.private = private
        self.uid = uid
        self.gid = gid
        self.deadline = deadline
        self.job: RecoveryJob | None = None
        self._stage_until: float | None = None

    def _run(self, action: str, request: object) -> dict:
        backend = Path(__file__).resolve().parent.parent
        command = [sys.executable, "-I", "-B", "-c", _WORKER, str(backend), action]
        timeout = 10 if self.deadline is None else min(10, self.deadline - monotonic())
        if timeout <= 0:
            raise subprocess.TimeoutExpired(command, 0)
        process = subprocess.run(
            command, input=_json(request), capture_output=True, timeout=timeout, env=self.settings.worker_environment(),
            user=self.uid, group=self.gid, extra_groups=[], umask=0o077,
        )
        if process.returncode or len(process.stdout) > 1024:
            raise ValueError("recovery worker rejected the request")
        output = json.loads(process.stdout)
        if not isinstance(output, dict):
            raise ValueError("invalid recovery worker response")
        return output

    def _save(self) -> None:
        job = self.job
        if job is not None:
            _write(self.private, _STATE_NAME, _json(asdict(job)))

    def _publish(self, now: datetime, *, manual: bool) -> None:
        job = self.job
        if not manual and job is not None and job.sections:
            _write(self.acks, _JOB_NAME, _json({"schema_version": 1, "job_id": job.job, "sections": job.sections,
                                              "max_depth": _MAX_PAGES - 1}), gid=0, mode=0o644)
        else:
            _remove(self.acks, _JOB_NAME)
        self._publish_status(now)

    def _publish_status(self, now: datetime) -> None:
        job = self.job
        if job is None or job.outage_after is None:
            return
        status = ("in_progress" if job.sections or job.retry_after is not None
                  else "limited" if "limited" in job.finished.values() else "verified")
        if status in _FINAL_COVERAGE:
            if job.finished_at is None:
                job.finished_at = max(job.started, int(now.timestamp()))
                self._save()
            self._write_status(job.outage_after, status, now, verified_at=job.finished_at)
        else:
            self._write_status(job.outage_after, status, now)

    def _write_status(self, baseline: int, status: str, now: datetime, *, verified_at: int | None = None) -> None:
        path = self.settings.majestic_recovery_status_path
        if path is None:
            return
        timestamp = int(now.timestamp())
        record = {"schema_version": 1, "outage_after": baseline,
                  "verified_at": timestamp if verified_at is None else verified_at, "journal_backfill": status}
        with _status_directory(path, self.settings.majestic_family_snapshot_path) as directory:
            previous = _read_status(directory, path.name)
            if previous is not None:
                self._retain_receipt(directory, path.name, previous, timestamp)
                previous_baseline = previous["outage_after"]
                if previous_baseline == baseline and previous["journal_backfill"] == status:
                    return
            self._retain_receipt(directory, path.name, record, timestamp)
            if previous is None or previous["outage_after"] <= baseline:
                _write(directory, path.name, _json(record), gid=self.gid, mode=0o640)

    def _retain_receipt(self, directory: int, status_name: str, record: dict, timestamp: int) -> None:
        status = record["journal_backfill"]
        if status not in _FINAL_COVERAGE or not timestamp - _RECEIPT_RETENTION.total_seconds() < record["verified_at"] <= timestamp:
            return
        baseline = record["outage_after"]
        name = _receipt_name(status_name, baseline)
        try:
            retained = _read_status(directory, name)
        except (OSError, ValueError, RecursionError):
            retained = None
        if (retained is not None and retained["outage_after"] == baseline
                and retained["journal_backfill"] in {status, "verified"}):
            return
        _write(directory, name, _json(record), gid=self.gid, mode=0o640)

    def _has_verified_receipt(self, baseline: int, now: datetime) -> bool:
        path = self.settings.majestic_recovery_status_path
        assert path is not None
        try:
            with _status_directory(path, self.settings.majestic_family_snapshot_path) as directory:
                record = _read_status(directory, _receipt_name(path.name, baseline))
        except (OSError, ValueError, RecursionError):
            return False
        return (record is not None and record["outage_after"] == baseline
                and record["journal_backfill"] == "verified" and record["verified_at"] <= now.timestamp())

    def _prune_receipts(self, now: datetime) -> None:
        path = self.settings.majestic_recovery_status_path
        if path is None:
            return
        cutoff = (now - _RECEIPT_RETENTION).timestamp()
        pattern = re.compile(rf"{re.escape(path.name)}\.outage-([1-9][0-9]{{0,18}})\.json")
        with _status_directory(path, self.settings.majestic_family_snapshot_path) as directory:
            for name in os.listdir(directory):
                match = pattern.fullmatch(name)
                if match is None:
                    continue
                try:
                    receipt = _read_status(directory, name)
                except (OSError, ValueError, RecursionError):
                    continue
                if (receipt is not None and receipt["outage_after"] == int(match[1])
                        and receipt["journal_backfill"] in _FINAL_COVERAGE and receipt["verified_at"] <= cutoff):
                    _remove(directory, name)

    def _discard_prefix(self, section: str, job_id: str) -> None:
        for depth in range(_MAX_PAGES):
            _remove(self.private, f"{job_id}.{section}.{depth:02d}.json")

    def prune(self) -> None:
        job = self.job
        for directory in (self.private, self.acks):
            for name in os.listdir(directory):
                match = _JOB_CHUNK.fullmatch(name)
                if match and (job is None or match[1] != job.job or match[2] not in job.sections):
                    _remove(directory, name)

    def _defer(self, now: datetime) -> None:
        job = self.job
        assert job is not None
        sections = job.sections
        if job.retries < len(_RETRY_DELAYS):
            job.retry_after = int((now + _RETRY_DELAYS[job.retries]).timestamp())
            job.finished.update({section: "retryable" for section in sections})
        else:
            job.finished.update({section: "limited" for section in sections})
        self._save()
        for section in sections:
            self._discard_prefix(section, job.job)

    def _readmit_due(self, now: datetime, anchors: dict[str, str]) -> None:
        job = self.job
        if job is None or job.sections or job.retry_after is None or now.timestamp() < job.retry_after:
            return
        job.retry_after = None
        sections = []
        for section, status in job.finished.items():
            if status == "retryable":
                if anchors.get(section) == job.anchors[section]:
                    sections.append(section)
                else:
                    job.finished[section] = "limited"
        if sections:
            for section in sections:
                del job.finished[section]
            job.job = f"god-gap-{uuid4().hex[:16]}"
            job.started = int(now.timestamp())
            job.attempt = 1
            job.retries += 1
        self._save()

    def _finish_superseded_job(self, job: RecoveryJob, now: datetime) -> bool:
        finished = job.finished.copy()
        for section, anchor in job.anchors.items():
            if finished.get(section) in _FINAL_COVERAGE:
                continue
            # Empty chunks make this an exact checkpoint check without importing history.
            result = self._run("repair", {"section": section, "anchor": anchor, "chunks": []}).get("result")
            if result not in _FINAL_COVERAGE:
                return False
            finished[section] = result
        if finished != job.finished:
            job.finished = finished
            job.retry_after = None
            self._save()
        self._publish_status(now)
        return True

    def _advance(self, now: datetime, anchors: dict[str, str]) -> float:
        job = self.job
        assert job is not None
        progress = job.started
        retry = False
        for section in job.sections:
            chunks = []
            for depth in range(_MAX_PAGES):
                try:
                    chunks.append(json.loads(_read(self.private, f"{job.job}.{section}.{depth:02d}.json", uid=0,
                                                   size=MAX_SNAPSHOT_BYTES, mode=0o600)))
                except FileNotFoundError:
                    break
            if not chunks and anchors.get(section) == job.anchors[section]:
                continue
            result = self._run("repair", {"section": section, "anchor": job.anchors[section], "chunks": chunks}).get("result")
            if chunks and result in {"searching", "waiting"}:
                # Only the validated contiguous prefix in private storage counts as progress.
                observed = _epoch(chunks[-1]["capture"]["observed_at"])
                if job.started <= observed <= now.timestamp():
                    progress = max(progress, observed)
            if result == "verified":
                job.finished[section] = "verified"
            elif result == "shifted":
                retry = True
            elif result == "limited" or (result == "searching" and len(chunks) >= _MAX_PAGES):
                job.finished[section] = "limited"
            if section in job.finished:
                self._save()
                self._discard_prefix(section, job.job)
        if retry and job.sections:
            prior_job = job.job
            if job.attempt < _MAX_ATTEMPTS and now.timestamp() - job.started < _MAX_AGE.total_seconds():
                job.job = f"god-gap-{uuid4().hex[:16]}"
                job.attempt += 1
                progress = job.started
            else:
                self._defer(now)
                return now.timestamp()
            self._save()
            for section in job.anchors:
                self._discard_prefix(section, prior_job)
        return min(job.started + _MAX_TOTAL_AGE.total_seconds(), progress + _MAX_AGE.total_seconds())

    def prepare(self, now: datetime) -> None:
        snapshot_path = self.settings.majestic_family_snapshot_path
        assert snapshot_path is not None
        self._stage_until = None
        self._prune_receipts(now)
        try:
            self.job = RecoveryJob.from_bytes(_read(self.private, _STATE_NAME, uid=0, size=4096, mode=0o600))
        except FileNotFoundError:
            pass
        job = self.job
        try:
            _NATIVE_MANUAL_CONFIG.lstat()
        except FileNotFoundError:
            manual = False
        else:
            manual = True
        try:
            snapshot = validated_snapshot(read_capture_envelope(snapshot_path), now=now)
        except (OSError, ValueError, RecursionError):
            snapshot = None
        if snapshot is None or snapshot["status"] != "ready":
            self._publish(now, manual=True)
            return

        anchors = self._run("gaps", {})
        if not all(key in JOURNALS and isinstance(value, str) and _epoch(value) > 0 for key, value in anchors.items()):
            raise ValueError("invalid stored recovery anchors")
        if job is not None and job.outage_after is None and self.settings.majestic_recovery_status_path is not None:
            baseline = _witness(self.uid, job.anchors, now)
            if baseline is not None and baseline < job.started:
                job.outage_after = baseline
                self._save()
        pending_original_anchor = job is not None and any(
            anchors.get(section) == anchor and job.finished.get(section) in (None, "retryable")
            for section, anchor in job.anchors.items()
        )
        if (anchors and not pending_original_anchor
                and (job is None or any(job.anchors.get(section) != anchor for section, anchor in anchors.items()))
                and (job is None or self._finish_superseded_job(job, now))):
            self.job = RecoveryJob(f"god-gap-{uuid4().hex[:16]}", int(now.timestamp()), 1, anchors, {},
                                   _witness(self.uid, anchors, now))
            self._save()
            if job is not None:
                for section in job.anchors:
                    self._discard_prefix(section, job.job)
        if not manual:
            if self.job is not None and self.job.sections:
                if now.timestamp() - self.job.started >= _MAX_TOTAL_AGE.total_seconds():
                    self._defer(now)
                else:
                    deadline = self._advance(now, anchors)
                    if self.job.sections:
                        if now.timestamp() >= deadline:
                            self._defer(now)
                        else:
                            self._stage_until = deadline
            self._readmit_due(now, anchors)
            if self.job is not None and self.job.sections and self._stage_until is None:
                self._stage_until = self.job.started + _MAX_AGE.total_seconds()
        self._publish(now, manual=manual)
        if not anchors and self.settings.majestic_recovery_status_path is not None:
            baseline = _witness(self.uid, {}, now)
            if (baseline is not None and (self.job is None or self.job.outage_after != baseline)
                    and not self._has_verified_receipt(baseline, now)):
                if self._run("continuity", {"outage_after": baseline}) == {"verified": True}:
                    self._write_status(baseline, "verified", now)

    def stage(self, job_id: str, section: str, depth: int, body: bytes, now: datetime) -> dict | None:
        if not _JOB_ID.fullmatch(job_id):
            return None
        chunk = validated_history_chunk(json.loads(body), now=now)
        if chunk["job_id"] != job_id or chunk["depth"] != depth or chunk["capture"]["section"] != section:
            raise InvalidMajesticSnapshot("recovery chunk does not match its receipt")
        job = self.job
        if (job is None or job_id != job.job or section not in job.sections or not 0 <= depth < _MAX_PAGES
                or self._stage_until is None or now.timestamp() >= self._stage_until):
            return {**_ACKNOWLEDGED, "load_more_available": False}
        name = f"{job_id}.{section}.{depth:02d}.json"
        try:
            previous = _read(self.private, name, uid=0, size=MAX_SNAPSHOT_BYTES, mode=0o600)
        except FileNotFoundError:
            _write(self.private, name, body)
        else:
            if previous != body:
                raise InvalidMajesticSnapshot("recovery chunk conflicts with its retained copy")
        return {**_ACKNOWLEDGED, "load_more_available": chunk["capture"]["data"]["load_more_available"]}


async def _worker(action: str, payload: dict, settings: HistoryRuntime, now: datetime) -> dict:
    database = Database(settings.database_path)
    store = MajesticJournalStore(database, PersonalDataCipher(settings.pii_encryption_key), clock=lambda: now)
    if action == "gaps":
        rows = await database.fetchall("SELECT section, checkpoint_observed_at FROM majestic_journal_checkpoints WHERE status = 'gap' AND encrypted_window IS NOT NULL")
        return {row["section"]: row["checkpoint_observed_at"] for row in rows}
    if action == "continuity":
        current = read_capture_envelope(settings.majestic_family_snapshot_path)
        snapshot = validated_snapshot(current, now=now)
        baseline = payload["outage_after"]
        if type(baseline) is not int or not 0 < baseline < now.timestamp() or snapshot["status"] != "ready":
            return {"verified": False}
        stamps = {section["section"]: datetime.fromisoformat(section["observed_at"]) for section in current["captures"]}
        async with database.transaction(immediate=False) as connection:
            for section in JOURNALS:
                row = await (await connection.execute(
                    """SELECT status, last_observed_at, checkpoint_observed_at, last_gap_at, encrypted_window
                    FROM majestic_journal_checkpoints WHERE section = ?""", (section,),
                )).fetchone()
                if (
                    row is None or row["status"] not in {"new", "repeat"} or row["encrypted_window"] is None
                    or row["checkpoint_observed_at"] != row["last_observed_at"]
                    or datetime.fromisoformat(row["last_observed_at"]) != stamps[section]
                    or _epoch(row["last_observed_at"]) <= baseline
                    or row["last_gap_at"] is not None and _epoch(row["last_gap_at"]) >= baseline
                    or not _same_repair_rows(store._read_checkpoint_entries(section, row), snapshot["sections"][section]["entries"], section)
                ):
                    return {"verified": False}
        return {"verified": True}
    section = payload["section"]
    checkpoint = await store.checkpoint(section)
    if checkpoint is None:
        return {"result": "limited"}
    if checkpoint.status != "gap":
        covered = checkpoint.checkpoint_observed_at is not None and checkpoint.checkpoint_observed_at > payload["anchor"]
        return {"result": "verified" if covered else "limited"}
    if checkpoint.checkpoint_observed_at != payload["anchor"]:
        return {"result": "limited"}
    chunks = payload["chunks"]
    try:
        checked_section, _ = _recent_repair_entries(chunks, now)
    except InvalidMajesticSnapshot:
        return {"result": "shifted"}
    if checked_section != section:
        raise ValueError("recovery section mismatch")
    current = read_capture_envelope(settings.majestic_family_snapshot_path)
    snapshot = validated_snapshot(current, now=now)
    if snapshot["status"] != "ready":
        return {"result": "waiting"}
    try:
        recovered = await store.repair_live_window(chunks, current)
    except InvalidMajesticSnapshot as error:
        if str(error) == _REPAIR_HEAD_MISMATCH and snapshot["sections"][section]["load_more_available"]:
            latest = next(capture["observed_at"] for capture in current["captures"] if capture["section"] == section)
            first = chunks[0]["capture"]["observed_at"]
            return {"result": "shifted" if datetime.fromisoformat(latest) >= datetime.fromisoformat(first) else "waiting"}
        if str(error) == "journal repair requires one unambiguous older checkpoint anchor":
            coverage = "searching" if chunks[-1]["capture"]["data"]["load_more_available"] else "limited"
            return {"result": coverage}
        return {"result": "waiting"}
    return {"result": "verified" if recovered else "waiting"}


def main() -> int:
    from .majestic_history_runtime import service_account

    if os.getuid() != service_account("GOD_HISTORY_APP_USER").pw_uid or len(sys.argv) != 2 or sys.argv[1] not in {"gaps", "repair", "continuity"}:
        return 2
    limit = _MAX_PAGES * MAX_SNAPSHOT_BYTES + 1024
    try:
        body = sys.stdin.buffer.read(limit + 1)
        if len(body) > limit:
            return 2
        result = asyncio.run(_worker(sys.argv[1], json.loads(body), HistoryRuntime.from_values(os.environ), datetime.now(UTC)))
    except (OSError, sqlite3.Error, KeyError, ValueError, RecursionError, PersonalDataError):
        return 2
    print(_json(result).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
