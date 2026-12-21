"""Queue and retain confirmed GOD cap results from the website's local archive."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from aiosqlite import Connection

from .db import Database
from .gatherings import Gatherings, RosterSnapshot
from .majestic_captures import (
    FAMILY_ID, NO_OPPONENT_LABELS, _damage, _label, _load_archive, _number, _timestamp,
)
from .outbox import OutboxService


CAPTURE_RESULT_TOPIC = "majestic.capture_result"
CAPTURE_RESULT_AGGREGATE = "majestic_capture_result"
_CAPTURE_KEY_PREFIX = "majestic:capture-result"
_ROLLBACK_SCOPE_ERROR = "capture result delivery scope is invalid"
_UNCONFIRMED_CAPTURE_STATUSES = ("active", "started", "planned", "scheduled", "finished")


def capture_result_key(guild_id: int, match_id: int) -> str:
    return f"{_CAPTURE_KEY_PREFIX}:{guild_id}:{match_id}"


def capture_revision_key(guild_id: int, match_id: int, revision: int) -> str:
    return f"{capture_result_key(guild_id, match_id)}:revision:{revision}"


def _now(at: datetime | None) -> str:
    instant = at if at is not None else datetime.now(UTC)
    if instant.utcoffset() is None:
        raise ValueError("a capture delivery time requires a UTC offset")
    return instant.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _rank_order(player: dict[str, Any]) -> tuple[float, str]:
    return -player["damage"], player["name"]


def _static_ids(values: object, player_count: int) -> list[int] | None:
    if not isinstance(values, list) or len(values) != player_count:
        return None
    ids = set()
    for value in values:
        player_id = _number(value)
        if player_id is None or player_id in ids:
            return None
        ids.add(player_id)
    return sorted(ids)


def _archived_static_ids(own_side: dict[str, Any], scoreboard: list[dict[str, Any]]) -> list[int] | None:
    # Older archives retain the IDs on the normalized side. Its full scoreboard must match the final proof.
    players = own_side.get("players")
    if not isinstance(players, list) or len(players) != len(scoreboard):
        return None
    archived_scores = []
    for player in players:
        if not isinstance(player, dict):
            return None
        name, damage = _label(player.get("name")), _damage(player.get("damage"))
        if name is None or damage is None:
            return None
        archived_scores.append({"name": name, "damage": damage})
    if sorted(archived_scores, key=_rank_order) != scoreboard:
        return None
    return _static_ids([player.get("id") for player in players], len(scoreboard))


def _unconfirmed_capture(key: str, match: dict[str, Any]) -> tuple[int, str, str, str] | None:
    # Missing damage can leave even a finished official duel without a confirmed result.
    if match.get("status") not in _UNCONFIRMED_CAPTURE_STATUSES:
        return None
    match_id = _number(match.get("id"))
    played_at = _timestamp(match.get("started_at"))
    attacker, defender = match.get("attacker"), match.get("defender")
    if match_id is None or str(match_id) != key or played_at is None:
        return None
    if not isinstance(attacker, dict) or not isinstance(defender, dict):
        return None
    attacker_id = _number(attacker.get("id"))
    defender_id = _number(defender.get("id"))
    if attacker_id is None or defender_id is None or attacker_id == defender_id:
        return None
    if attacker_id == FAMILY_ID:
        opponent, direction = defender, "attack"
    elif defender_id == FAMILY_ID:
        opponent, direction = attacker, "defense"
    else:
        return None
    name = _label(opponent.get("name"))
    if name is None or name.casefold() in NO_OPPONENT_LABELS:
        return None
    return match_id, played_at, name, direction


def _confirmed_result(
    key: str, match: dict[str, Any], families: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    confirmed = match.get("_confirmed_result")
    if not isinstance(confirmed, dict):
        return None
    match_id = _number(confirmed.get("match_id"))
    played_at = _timestamp(confirmed.get("played_at"))
    finished_at = _timestamp(confirmed.get("finished_at"))
    if (match_id is None or str(match_id) != key or match.get("id") != match_id
            or played_at is None or finished_at is None or finished_at < played_at):
        return None
    opponent = _label(confirmed.get("opponent"))
    if opponent is None:
        metadata = families.get(str(confirmed.get("opponent_id")), {})
        if isinstance(metadata, dict):
            opponent = _label(metadata.get("name"))
    if opponent is None or opponent.casefold() in NO_OPPONENT_LABELS:
        return None
    players = confirmed.get("players")
    if not isinstance(players, list) or not players:
        return None
    scoreboard = []
    for player in players:
        if not isinstance(player, dict):
            return None
        name, damage = _label(player.get("name")), _damage(player.get("damage"))
        if name is None or damage is None:
            return None
        scoreboard.append({"name": name, "damage": damage})

    outcome = confirmed.get("outcome")
    attacker, defender = match.get("attacker"), match.get("defender")
    direction = None
    if isinstance(attacker, dict) and isinstance(defender, dict):
        opponent_id = _number(confirmed.get("opponent_id"))
        if opponent_id is not None and opponent_id != FAMILY_ID:
            if (attacker.get("id"), defender.get("id")) == (FAMILY_ID, opponent_id):
                direction = "attack"
            elif (attacker.get("id"), defender.get("id")) == (opponent_id, FAMILY_ID):
                direction = "defense"
    scoreboard.sort(key=_rank_order)
    result = {
        "match_id": match_id, "played_at": played_at, "finished_at": finished_at,
        "opponent": opponent, "outcome": outcome if outcome in ("win", "loss") else None,
        "players": scoreboard, "capture_direction": direction,
    }
    player_ids = _static_ids(confirmed.get("player_static_ids"), len(scoreboard))
    if ("player_static_ids" not in confirmed and direction is not None
            and _timestamp(match.get("started_at")) == played_at
            and _timestamp(match.get("ended_at")) == finished_at):
        own_side = attacker if direction == "attack" else defender
        player_ids = _archived_static_ids(own_side, scoreboard)
    if player_ids is not None:
        result["player_static_ids"] = player_ids
    return result


def _read_results(
    path: Path, *, include_scheduled: bool = True,
) -> tuple[str, list[dict[str, Any]], list[tuple[int, str, str, str]]] | None:
    archive = _load_archive(path)
    observed_at = _timestamp(archive.observed_at)
    if observed_at is None:
        return None
    results = []
    unconfirmed = []
    for key, match in archive.matches.items():
        if not isinstance(match, dict) or match.get("source") is not None:
            continue
        if result := _confirmed_result(key, match, archive.families):
            results.append(result)
            continue
        if not include_scheduled and match.get("status") in ("planned", "scheduled"):
            continue
        if pending := _unconfirmed_capture(key, match):
            unconfirmed.append(pending)
    return observed_at, sorted(results, key=lambda result: (result["finished_at"], result["match_id"])), unconfirmed


class CaptureResultsStore:
    def __init__(
        self, database: Database, *, guild_id: int, archive_path: Path, publish_from: datetime | None = None,
    ) -> None:
        self.database = database
        self.guild_id = guild_id
        self.archive_path = archive_path
        self.publish_from = _now(publish_from) if publish_from is not None else None
        self.outbox = OutboxService(database)
        self.gatherings = Gatherings(database, guild_id)

    async def ingest(
        self, channel_id: int, *, now: datetime | None = None, source: RosterSnapshot | None = None,
    ) -> int:
        if type(channel_id) is not int or channel_id <= 0:
            raise ValueError("a capture result requires a valid Discord channel")
        checked_at = _now(now)
        observation = await asyncio.to_thread(_read_results, self.archive_path)
        if observation is None:
            return 0
        observed_at, results, unconfirmed = observation

        queued = 0
        async with self.database.transaction() as connection:
            await connection.execute(
                """
                INSERT INTO family_capture_results_state(guild_id,activated_at,publish_from) VALUES (?,?,?)
                ON CONFLICT(guild_id) DO UPDATE SET publish_from=excluded.publish_from
                WHERE ? AND excluded.publish_from < family_capture_results_state.publish_from
                """, (self.guild_id, checked_at, self.publish_from or checked_at, self.publish_from is not None),
            )
            async with connection.execute(
                "SELECT publish_from FROM family_capture_results_state WHERE guild_id=?", (self.guild_id,),
            ) as cursor:
                activation = await cursor.fetchone()
            for result in results:
                if result["played_at"] < activation["publish_from"] or result["finished_at"] > checked_at:
                    continue
                match_id, direction = result["match_id"], result.get("capture_direction")
                result = {key: value for key, value in result.items() if key != "capture_direction"}
                result_json = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
                inserted = await connection.execute(
                    """
                    INSERT INTO family_capture_result_deliveries(
                        guild_id,match_id,discord_channel_id,result_json,queued_at,capture_direction
                    ) VALUES (?,?,?,?,?,?)
                    ON CONFLICT(guild_id,match_id) DO NOTHING
                    """, (self.guild_id, match_id, channel_id, result_json, checked_at, direction),
                )
                if inserted.rowcount:
                    await self.outbox.enqueue(
                        CAPTURE_RESULT_TOPIC, CAPTURE_RESULT_AGGREGATE, str(match_id),
                        {"guild_id": self.guild_id, "channel_id": channel_id, "match_id": match_id},
                        dedupe_key=capture_result_key(self.guild_id, match_id), connection=connection,
                    )
                    queued += 1
                elif direction is not None:
                    await connection.execute(
                        """
                        UPDATE family_capture_result_deliveries SET capture_direction=?
                        WHERE guild_id=? AND match_id=? AND capture_direction IS NULL
                        """, (direction, self.guild_id, match_id),
                    )
                queued += await self._observe_result(connection, channel_id, result, result_json, observed_at)
            queued += await self._resume_after_rollback(connection, channel_id, observed_at)
            await self.gatherings.reconcile_capture_results(
                connection, datetime.fromisoformat(checked_at), source or RosterSnapshot("awaiting_capture", None, {}),
                unconfirmed_captures=unconfirmed, archive_observed_at=datetime.fromisoformat(observed_at),
            )
        return queued

    async def _resume_after_rollback(self, connection: Connection, channel_id: int, observed_at: str) -> int:
        # An older worker cannot dispatch a revision payload. Keep the original job and backoff.
        cursor = await connection.execute(
            """
            UPDATE outbox AS job SET status='pending'
            WHERE job.status='dead' AND job.last_error=? AND job.attempts>0
              AND job.lock_token IS NULL AND job.locked_at IS NULL AND job.sent_at IS NULL
              AND job.topic=? AND job.aggregate_type=?
              AND EXISTS (
                  SELECT 1 FROM family_capture_result_revisions revision
                  JOIN family_capture_result_deliveries delivery USING (guild_id,match_id)
                  WHERE revision.guild_id=? AND delivery.discord_channel_id=? AND revision.observed_at=?
                    AND revision.desired_revision>revision.applied_revision
                    AND job.aggregate_id=CAST(revision.match_id AS TEXT)
                    AND job.dedupe_key=? || revision.match_id || ':revision:' || revision.desired_revision
                    AND job.payload_json=json_object('channel_id',delivery.discord_channel_id,'guild_id',revision.guild_id,
                                                     'match_id',revision.match_id,'revision',revision.desired_revision)
              )
            """, (_ROLLBACK_SCOPE_ERROR, CAPTURE_RESULT_TOPIC, CAPTURE_RESULT_AGGREGATE, self.guild_id, channel_id,
                  observed_at, f"{_CAPTURE_KEY_PREFIX}:{self.guild_id}:"),
        )
        return cursor.rowcount

    async def _observe_result(
        self, connection: Connection, channel_id: int, result: dict[str, Any], result_json: str, observed_at: str,
    ) -> int:
        match_id = result["match_id"]
        key = (self.guild_id, match_id)
        async with connection.execute(
            """
            SELECT delivery.discord_channel_id, delivery.attempt_started_at, revision.observed_at,
                   COALESCE(revision.desired_revision,0) AS desired_revision,
                   COALESCE(revision.desired_json,delivery.result_json) AS desired_json,
                   COALESCE(revision.publication_deferred,0) AS publication_deferred
            FROM family_capture_result_deliveries delivery
            LEFT JOIN family_capture_result_revisions revision USING (guild_id,match_id)
            WHERE delivery.guild_id=? AND delivery.match_id=?
            """, key,
        ) as cursor:
            row = await cursor.fetchone()
        if row is None or (row["observed_at"] is not None and row["observed_at"] > observed_at):
            return 0

        revision = row["desired_revision"]
        previous = json.loads(row["desired_json"])
        previous["players"] = sorted(previous["players"], key=_rank_order)
        previous_ids = previous.pop("player_static_ids", None)
        player_ids = result.get("player_static_ids")
        changed = previous != {key: value for key, value in result.items() if key != "player_static_ids"}
        repeated_observation = row["observed_at"] == observed_at and (
            changed or previous_ids is not None or player_ids is None
        )
        publication_deferred = bool(row["publication_deferred"])
        original_channel_active = row["discord_channel_id"] == channel_id
        if repeated_observation:
            if not (original_channel_active and publication_deferred):
                return 0
            result_json = row["desired_json"]
        elif (changed or previous_ids != player_ids) and row["attempt_started_at"] is None:
            # The first publication has not started. Keep its existing job and send the newest proof.
            await connection.execute(
                "UPDATE family_capture_result_deliveries SET result_json=? WHERE guild_id=? AND match_id=?",
                (result_json, *key),
            )
        elif changed:
            revision += 1
            publication_deferred = True

        queued = 0
        if original_channel_active and publication_deferred:
            dedupe_key = capture_revision_key(self.guild_id, match_id, revision)
            existing = await connection.execute_fetchall("SELECT 1 FROM outbox WHERE dedupe_key=?", (dedupe_key,))
            await self.outbox.enqueue(
                CAPTURE_RESULT_TOPIC, CAPTURE_RESULT_AGGREGATE, str(match_id),
                {"guild_id": self.guild_id, "channel_id": channel_id, "match_id": match_id, "revision": revision},
                dedupe_key=dedupe_key, connection=connection,
            )
            queued = int(not existing)
            publication_deferred = False
        await connection.execute(
            """
            INSERT INTO family_capture_result_revisions(
                guild_id,match_id,observed_at,desired_revision,desired_json,publication_deferred
            ) VALUES (?,?,?,?,?,?)
            ON CONFLICT(guild_id,match_id) DO UPDATE SET observed_at=excluded.observed_at,
                desired_revision=excluded.desired_revision, desired_json=excluded.desired_json,
                publication_deferred=excluded.publication_deferred
            """, (*key, observed_at, revision, result_json, int(publication_deferred)),
        )
        return queued

    async def get_delivery(self, match_id: int, channel_id: int) -> dict[str, Any] | None:
        row = await self.database.fetchone(
            """
            SELECT result_json,attempt_started_at,discord_message_id FROM family_capture_result_deliveries
            WHERE guild_id=? AND match_id=? AND discord_channel_id=?
            """, (self.guild_id, match_id, channel_id),
        )
        if row is None:
            return None
        return {**json.loads(row["result_json"]), "attempt_started_at": row["attempt_started_at"],
                "discord_message_id": row["discord_message_id"]}

    async def mark_attempt(self, match_id: int, channel_id: int, *, at: datetime | None = None) -> str | None:
        async with self.database.transaction() as connection:
            async with connection.execute(
                """
                UPDATE family_capture_result_deliveries SET attempt_started_at=COALESCE(attempt_started_at,?)
                WHERE guild_id=? AND match_id=? AND discord_channel_id=? AND discord_message_id IS NULL
                RETURNING attempt_started_at
                """, (_now(at), self.guild_id, match_id, channel_id),
            ) as cursor:
                row = await cursor.fetchone()
        return row["attempt_started_at"] if row is not None else None

    async def record_sent(
        self, match_id: int, channel_id: int, message_id: int, *, at: datetime | None = None,
    ) -> bool:
        if type(message_id) is not int or message_id <= 0:
            raise ValueError("a capture result receipt requires a valid Discord message")
        message = str(message_id)
        async with self.database.transaction() as connection:
            async with connection.execute(
                """
                SELECT discord_message_id FROM family_capture_result_deliveries
                WHERE guild_id=? AND match_id=? AND discord_channel_id=? AND attempt_started_at IS NOT NULL
                """, (self.guild_id, match_id, channel_id),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None or row["discord_message_id"] not in (None, message):
                return False
            if row["discord_message_id"] is None:
                await connection.execute(
                    """
                    UPDATE family_capture_result_deliveries SET discord_message_id=?,sent_at=?
                    WHERE guild_id=? AND match_id=?
                    """, (message, _now(at), self.guild_id, match_id),
                )
                await self.gatherings.capture_result_delivered(connection, match_id)
            return True

    async def get_revision(self, match_id: int, channel_id: int) -> dict[str, Any] | None:
        row = await self.database.fetchone(
            """
            SELECT revision.desired_json, revision.desired_revision, revision.applied_revision, delivery.discord_message_id
            FROM family_capture_result_revisions revision
            JOIN family_capture_result_deliveries delivery USING (guild_id,match_id)
            WHERE revision.guild_id=? AND revision.match_id=? AND delivery.discord_channel_id=?
            """, (self.guild_id, match_id, channel_id),
        )
        if row is None:
            return None
        return {**json.loads(row["desired_json"]), "desired_revision": row["desired_revision"],
                "applied_revision": row["applied_revision"], "discord_message_id": row["discord_message_id"]}

    async def record_revision(
        self, match_id: int, channel_id: int, message_id: int, revision: int, *, at: datetime | None = None,
    ) -> bool:
        async with self.database.transaction() as connection:
            async with connection.execute(
                "SELECT applied_revision FROM family_capture_result_revisions WHERE guild_id=? AND match_id=?",
                (self.guild_id, match_id),
            ) as cursor:
                previous = await cursor.fetchone()
            updated = await connection.execute(
                """
                UPDATE family_capture_result_revisions AS target
                SET applied_at=CASE WHEN applied_revision=? THEN applied_at ELSE ? END, applied_revision=?
                WHERE guild_id=? AND match_id=? AND applied_revision<=? AND desired_revision>=?
                  AND EXISTS (SELECT 1 FROM family_capture_result_deliveries delivery
                              WHERE delivery.guild_id=target.guild_id AND delivery.match_id=target.match_id
                                AND delivery.discord_channel_id=? AND delivery.discord_message_id=?)
                """, (revision, _now(at), revision, self.guild_id, match_id, revision, revision, channel_id, str(message_id)),
            )
            if updated.rowcount and previous["applied_revision"] < revision:
                await self.gatherings.capture_result_delivered(connection, match_id)
            return bool(updated.rowcount)
