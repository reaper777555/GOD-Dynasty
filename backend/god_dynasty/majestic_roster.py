"""Verified Discord profiles and guild join dates for the private Majestic roster."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import aiosqlite

from .config import Settings
from .db import Database
from .family_leave import presence_labels
from .family_roster import _nickname
from .security import PersonalDataCipher, PersonalDataError

if TYPE_CHECKING:
    from .web import DiscordGuildMember


async def note_roster_absences(
    connection: aiosqlite.Connection, guild_id: int, static_ids: Iterable[str], observed_at: int,
) -> None:
    # Retain the legacy membership evidence independently of the Discord join date.
    await connection.execute(
        """UPDATE majestic_roster_join_dates SET absent_at=?
        WHERE guild_id=? AND (absent_at IS NULL OR absent_at < verified_snapshot_at) AND verified_snapshot_at < ?
          AND static_id NOT IN (SELECT value FROM json_each(?))""",
        (observed_at, guild_id, observed_at, json.dumps(list(static_ids))),
    )


def _discord_join_date(value: object, zone: ZoneInfo) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        joined_at = datetime.fromisoformat(value)
        return joined_at.astimezone(zone).date().isoformat() if joined_at.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


async def _discord_members(
    connection: aiosqlite.Connection, settings: Settings, ids: str, *, leadership: bool,
    discord_members: Mapping[str, DiscordGuildMember] | None, status_only: bool = False,
) -> dict[str, dict[str, Any]]:
    async with connection.execute(
        """WITH requested(guild_id, static_id) AS (SELECT ?, value FROM json_each(?)),
           characters AS (
               SELECT i.guild_id, i.static_id, i.user_id, i.display_name, NULL AS primary_static_id
               FROM requested r
               JOIN member_identities i
                 ON i.guild_id=r.guild_id AND i.static_id=r.static_id AND i.proof<>'submitted'
               UNION ALL
               SELECT a.guild_id, a.static_id, i.user_id, i.display_name, i.static_id
               FROM requested r
               JOIN majestic_roster_secondary_characters a ON a.guild_id=r.guild_id AND a.static_id=r.static_id
               JOIN member_identities i ON i.guild_id=a.guild_id AND i.user_id=a.discord_user_id
                 AND i.binding_revision=a.primary_binding_revision AND i.proof<>'submitted'
               JOIN majestic_roster_links l ON l.id=a.link_id AND l.guild_id=a.guild_id AND l.static_id=a.static_id
                 AND l.discord_user_id=a.discord_user_id AND l.character_kind='secondary' AND l.status='linked'
                 AND l.binding_revision=i.binding_revision AND l.primary_static_id=i.static_id
               WHERE NOT EXISTS (
                   SELECT 1 FROM member_identities main
                   WHERE main.guild_id=a.guild_id AND main.static_id=a.static_id AND main.proof<>'submitted'
               )
           )
           SELECT r.static_id, b.user_id, b.primary_static_id, b.display_name, o.display_name AS observed_name,
                  o.has_family_role, s.encrypted_details,
                  c.user_id IS NOT NULL OR (b.user_id IS NULL AND EXISTS (
                      SELECT 1 FROM member_identities i JOIN member_identity_legacy_conflicts x USING(guild_id,user_id)
                      WHERE i.guild_id=r.guild_id AND i.static_id=r.static_id
                  )) AS conflicted
           FROM requested r
           LEFT JOIN characters b ON b.guild_id=r.guild_id AND b.static_id=r.static_id
           LEFT JOIN family_member_observations o ON o.user_id=b.user_id
           LEFT JOIN family_roster_snapshots s ON s.user_id=b.user_id
           LEFT JOIN member_identity_legacy_conflicts c ON c.guild_id=b.guild_id AND c.user_id=b.user_id
           """,
        (settings.guild_id, ids),
    ) as cursor:
        rows = await cursor.fetchall()
    cipher = PersonalDataCipher(settings.pii_encryption_key)
    zone = ZoneInfo(settings.timezone)
    result = {}
    for row in rows:
        static_id = row["static_id"]
        if row["conflicted"] or row["user_id"] is None:
            if leadership:
                result[static_id] = {"discord_link_status": "conflict" if row["conflicted"] else "unlinked"}
            continue

        user_id = str(row["user_id"])
        entry: dict[str, Any] = {"discord_linked": True}
        result[static_id] = entry
        member = discord_members.get(user_id) if discord_members is not None else None
        if discord_members is None:
            status = "unavailable"
        elif member is None:
            status = "outside_server"
        elif member.bot:
            member = None
            status = "unavailable"
        else:
            status = "active" if settings.member_role_id in member.roles else "without_role"
        if leadership or status == "outside_server":
            entry["discord_link_status"] = status
        if status_only:
            continue
        if not leadership and discord_members is not None and status != "active":
            continue

        details = {}
        if row["encrypted_details"] is not None:
            try:
                details = cipher.decrypt_mapping(row["encrypted_details"])
            except PersonalDataError:
                pass
        roles = details.get("roles")
        snapshot_is_active = bool(row["has_family_role"]) and isinstance(roles, list) and any(
            isinstance(role, list) and role and type(role[0]) is int and role[0] == settings.member_role_id for role in roles
        )
        if not leadership and discord_members is None and not snapshot_is_active:
            continue

        entry["discord_user_id"] = user_id
        if row["primary_static_id"] is not None:
            entry.update(discord_character_kind="secondary", discord_primary_static_id=row["primary_static_id"])
        name = member.display_name if member is not None else details.get("display_name") or details.get("nickname")
        if leadership and not name:
            name = row["observed_name"] or row["display_name"]
        if isinstance(name, str) and (display := _nickname(name, None, fallback="")):
            entry["discord_name"] = display
        joined_at = _discord_join_date(member.joined_at, zone) if member is not None and status == "active" else None
        if joined_at is None and snapshot_is_active and (status == "active" or not leadership and discord_members is None):
            joined_at = _discord_join_date(details.get("joined_at"), zone)
        if joined_at is not None:
            entry.update(joined_at=joined_at, joined_at_source="discord")
    return result


async def enrich_roster(
    database: Database, settings: Settings, snapshot: Mapping[str, Any], *, leadership: bool = False,
    discord_members: Mapping[str, DiscordGuildMember] | None = None, status_only: bool = False,
    show_leave: bool = True,
) -> list[dict[str, Any]]:
    members = snapshot.get("members", [])
    if not members:
        return []
    ids = json.dumps([member["static_id"] for member in members])
    async with database.read_transaction() as connection:
        matches = await _discord_members(connection, settings, ids, leadership=leadership, discord_members=discord_members,
                                         status_only=status_only)
        if show_leave and not status_only and any("discord_user_id" in row for row in matches.values()):
            labels = await presence_labels(connection, settings.guild_id)
            for entry in matches.values():
                if label := labels.get(entry.get("discord_user_id")):
                    entry["leave"] = label
    return [
        {**member, "joined_at": None, "joined_at_source": None, **matches.get(member["static_id"], {})}
        for member in members
    ]
