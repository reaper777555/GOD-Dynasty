"""Leadership-approved Discord linking to a verified game roster character."""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
import hmac
from time import time_ns
from uuid import uuid4

import aiosqlite

from .config import Settings
from .db import Database
from .discord_access import record_access_change
from .majestic_roster_characters import resolve_roster_character
from .majestic_roster_link_evidence import (
    RosterLinkConflict, RosterLinkEvidenceUnavailable as RosterLinkEvidenceUnavailable, require_roster_character,
)
from .member_identity import MemberIdentity, MemberIdentityConflict, MemberIdentityStore, normalize_static_id
from .outbox import OutboxService


ROSTER_LINK_TOPIC = "majestic.roster_link"


class RosterLinkLegacyConflict(RosterLinkConflict):
    """The target identity needs an explicit support review before linking."""


def can_link_roster_member(
    settings: Settings, actor_user_id: int, role_ids: Collection[int], *, character_kind: str = "primary",
) -> bool:
    if character_kind not in {"primary", "secondary"}:
        return False
    return (
        actor_user_id in settings.superadmin_user_ids
        or bool(settings.leadership_role_ids.intersection(role_ids))
        or (character_kind == "primary" and bool(settings.recruiter_role_ids.intersection(role_ids)))
    )


@dataclass(frozen=True, slots=True)
class RosterLink:
    id: str
    guild_id: int
    static_id: str
    discord_user_id: int
    discord_joined_at: str
    actor_user_id: int
    binding_revision: int
    status: str
    reason: str | None
    source_given_name: str = ""
    character_kind: str = "primary"
    primary_static_id: str | None = None
    needs_first_binding: bool = False


_FIELDS = ("id,guild_id,static_id,discord_user_id,discord_joined_at,actor_user_id,binding_revision,"
           "status,reason,source_given_name,character_kind,primary_static_id,needs_first_binding")


class RosterLinkStore:
    def __init__(self, database: Database, settings: Settings, identities: MemberIdentityStore, outbox: OutboxService) -> None:
        self.database = database
        self.settings = settings
        self.identities = identities
        self.outbox = outbox

    async def get(self, link_id: str) -> RosterLink | None:
        row = await self.database.fetchone(
            f"SELECT {_FIELDS} FROM majestic_roster_links WHERE guild_id=? AND id=?",
            (self.settings.guild_id, link_id),
        )
        return RosterLink(**dict(row)) if row is not None else None

    async def latest_receipt_ids(self, actor_user_id: int, *, can_link_secondary: bool) -> dict[str, str]:
        # Outbox timestamps retain fractional seconds lost by the link's integer timestamp.
        # Dropping the UTC suffix also puts an exact second before its fractional timestamps.
        rows = await self.database.fetchall(
            """
            WITH attempts AS (
                SELECT l.static_id, l.id, ROW_NUMBER() OVER (
                    PARTITION BY l.static_id
                    ORDER BY l.created_at DESC, rtrim(o.created_at, 'Z') DESC,
                             CASE l.status WHEN 'pending' THEN 0 WHEN 'linked' THEN 1 ELSE 2 END,
                             l.id DESC
                ) AS latest
                FROM majestic_roster_links l
                LEFT JOIN outbox o ON o.dedupe_key=? || l.id AND o.topic=?
                    AND o.aggregate_type='majestic_roster_link' AND o.aggregate_id=l.id
                WHERE l.guild_id=? AND l.actor_user_id=? AND (? OR l.character_kind='primary')
            )
            SELECT static_id, id FROM attempts WHERE latest=1
            """, (f"{ROSTER_LINK_TOPIC}:", ROSTER_LINK_TOPIC, self.settings.guild_id, actor_user_id, can_link_secondary),
        )
        return {row["static_id"]: row["id"] for row in rows}

    async def character(self, static_id: str) -> str:
        return await require_roster_character(self.database, self.settings, static_id)

    async def linked_discord_accounts(self) -> dict[str, str]:
        guild_id = self.settings.guild_id
        rows = await self.database.fetchall(
            """
            WITH confirmed AS (
                SELECT i.guild_id, i.user_id, i.static_id, i.binding_revision
                FROM member_identities i
                WHERE i.guild_id=? AND i.proof<>'submitted' AND NOT EXISTS (
                    SELECT 1 FROM member_identity_legacy_conflicts c
                    WHERE c.guild_id=i.guild_id AND c.user_id=i.user_id
                )
            )
            SELECT static_id, user_id FROM confirmed
            UNION ALL
            SELECT s.static_id, i.user_id FROM confirmed i
            JOIN majestic_roster_secondary_characters s
              ON s.guild_id=i.guild_id AND s.discord_user_id=i.user_id
             AND s.primary_binding_revision=i.binding_revision AND s.static_id<>i.static_id
            JOIN majestic_roster_links l ON l.id=s.link_id
              AND l.guild_id=s.guild_id AND l.static_id=s.static_id AND l.discord_user_id=s.discord_user_id
              AND l.character_kind='secondary' AND l.status='linked'
              AND l.binding_revision=i.binding_revision AND l.primary_static_id=i.static_id
            """, (guild_id,),
        )
        return {row["static_id"]: str(row["user_id"]) for row in rows}

    async def check_pair(
        self, connection: aiosqlite.Connection, static_id: str, discord_user_id: int, *,
        character_kind: str, primary_static_id: str | None = None,
    ) -> MemberIdentity | None:
        guild_id = self.settings.guild_id
        await self.require_resolved_identity(connection, discord_user_id)
        current = await self.identities.get(guild_id, discord_user_id, connection=connection)
        other = await self.identities.resolve_static(guild_id, static_id, connection=connection)
        if other is not None and (other.user_id != discord_user_id or character_kind == "secondary"):
            raise RosterLinkConflict("У игрока или Discord-аккаунта уже есть другая привязка.")
        async with connection.execute(
            "SELECT discord_user_id FROM majestic_roster_secondary_characters WHERE guild_id=? AND static_id=?",
            (guild_id, static_id),
        ) as cursor:
            secondary = await cursor.fetchone()
        if secondary is not None and (character_kind != "secondary" or secondary["discord_user_id"] != discord_user_id):
            raise RosterLinkConflict("Этот Static ID уже закреплён как твинк.")
        if character_kind == "secondary":
            if (current is None or not current.verified or current.static_id == static_id
                    or current.static_id != primary_static_id):
                raise RosterLinkConflict("Основной персонаж изменился. Проверьте аккаунт заново.")
        elif current is not None and current.static_id != static_id:
            raise RosterLinkConflict("У игрока или Discord-аккаунта уже есть другая привязка.")
        if (await self.identities.has_static_reservation(connection, guild_id, discord_user_id, static_id)
                or await self.identities.has_legacy_pending_claim(connection, guild_id, "", static_id)):
            raise RosterLinkConflict("Этот Static ID уже используется при выдаче роли по заявке.")
        if await self.identities.has_active_submitted_static_claim(connection, guild_id, discord_user_id, static_id):
            raise RosterLinkConflict("Этот Static ID указан в активной заявке другого Discord-аккаунта.")
        return current

    async def require_resolved_identity(self, connection: aiosqlite.Connection, discord_user_id: int) -> None:
        if await self.identities._legacy_conflict(connection, self.settings.guild_id, discord_user_id):
            raise RosterLinkLegacyConflict("Для этого Discord-аккаунта нужно сверить старый Static ID в техподдержке.")

    def _request_digest(self, key: str) -> str:
        return hmac.digest(self.settings.session_secret.encode(), f"majestic-roster-link:{key}".encode(), "sha256").hex()

    @staticmethod
    def _check_receipt(row: aiosqlite.Row | None, static_id: str, discord_user_id: int,
                       discord_joined_at: str, character_kind: str, primary_static_id: str | None) -> RosterLink | None:
        if row is None:
            return None
        link = RosterLink(**dict(row))
        if ((link.static_id, link.discord_user_id, link.discord_joined_at, link.character_kind, link.primary_static_id)
                != (static_id, discord_user_id, discord_joined_at, character_kind, primary_static_id)):
            raise RosterLinkConflict("Этот запрос уже относится к другой привязке.")
        return link

    async def replay(self, *, actor_user_id: int, static_id: str, discord_user_id: int,
                     discord_joined_at: str, idempotency_key: str, character_kind: str = "primary",
                     primary_static_id: str | None = None) -> RosterLink | None:
        row = await self.database.fetchone(
            f"SELECT {_FIELDS} FROM majestic_roster_links WHERE guild_id=? AND actor_user_id=? AND key_digest=?",
            (self.settings.guild_id, actor_user_id, self._request_digest(idempotency_key)),
        )
        return self._check_receipt(row, static_id, discord_user_id, discord_joined_at, character_kind, primary_static_id)

    async def queue(self, *, actor_user_id: int, static_id: str, discord_user_id: int, discord_joined_at: str,
                    idempotency_key: str, character_kind: str = "primary", primary_static_id: str | None = None) -> RosterLink:
        if self.settings.shadow_mode:
            raise RosterLinkConflict("Привязка недоступна в безопасном режиме.")
        if normalize_static_id(static_id) != static_id:
            raise RosterLinkConflict("Укажите корректный Static ID.")
        if not ((character_kind == "primary" and primary_static_id is None)
                or (character_kind == "secondary" and primary_static_id is not None
                    and normalize_static_id(primary_static_id) == primary_static_id)):
            raise RosterLinkConflict("Укажите основной Static ID для твинка из проверки аккаунта.")
        name = await self.character(static_id)
        guild_id = self.settings.guild_id
        given_name = name.split(maxsplit=1)[0]
        digest = self._request_digest(idempotency_key)
        async with self.database.transaction() as connection:
            async with connection.execute(
                f"SELECT {_FIELDS} FROM majestic_roster_links WHERE guild_id=? AND actor_user_id=? AND key_digest=?",
                (guild_id, actor_user_id, digest),
            ) as cursor:
                receipt = self._check_receipt(await cursor.fetchone(), static_id, discord_user_id, discord_joined_at,
                                              character_kind, primary_static_id)
            if receipt is not None:
                return receipt
            async with connection.execute(
                f"SELECT {_FIELDS} FROM majestic_roster_links WHERE guild_id=? AND status='pending' "
                "AND (discord_user_id=? OR static_id=?)",
                (guild_id, discord_user_id, static_id),
            ) as cursor:
                if await cursor.fetchone() is not None:
                    raise RosterLinkConflict("Для игрока или аккаунта уже идёт другая привязка.")

            current = await self.check_pair(connection, static_id, discord_user_id,
                                            character_kind=character_kind, primary_static_id=primary_static_id)
            needs_first_binding = current is None or not current.verified
            link = RosterLink(str(uuid4()), guild_id, static_id, discord_user_id, discord_joined_at, actor_user_id,
                              current.binding_revision if current is not None else 0,
                              "pending", None, given_name, character_kind, primary_static_id, needs_first_binding)
            now = int(datetime.now(UTC).timestamp())
            await connection.execute(
                f"INSERT INTO majestic_roster_links ({_FIELDS},key_digest,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (link.id, link.guild_id, link.static_id, link.discord_user_id, link.discord_joined_at,
                 link.actor_user_id, link.binding_revision, link.status, link.reason, link.source_given_name,
                 link.character_kind, link.primary_static_id, link.needs_first_binding, digest, now),
            )
            if character_kind == "secondary":
                await connection.execute(
                    """
                    INSERT INTO majestic_roster_secondary_characters
                        (guild_id,static_id,discord_user_id,primary_binding_revision,created_at,link_id)
                    VALUES (?,?,?,?,?,?)
                    ON CONFLICT(guild_id,static_id) DO UPDATE SET
                        primary_binding_revision=excluded.primary_binding_revision,
                        created_at=excluded.created_at,link_id=excluded.link_id
                    WHERE majestic_roster_secondary_characters.primary_binding_revision<>excluded.primary_binding_revision
                       OR EXISTS (SELECT 1 FROM majestic_roster_links old
                                  WHERE old.id=majestic_roster_secondary_characters.link_id AND old.status='failed')
                    """, (guild_id, static_id, discord_user_id, link.binding_revision, now, link.id),
                )
            await self.outbox.enqueue(
                ROSTER_LINK_TOPIC, "majestic_roster_link", link.id,
                {"guild_id": link.guild_id, "link_id": link.id}, dedupe_key=f"{ROSTER_LINK_TOPIC}:{link.id}",
                connection=connection,
            )
        return link

    async def binding(self, link: RosterLink, *, connection: aiosqlite.Connection | None = None) -> MemberIdentity | None:
        if connection is None:
            async with self.database.read_transaction() as snapshot:
                return await self.binding(link, connection=snapshot)
        if await self.identities._legacy_conflict(connection, link.guild_id, link.discord_user_id):
            return None
        current = await resolve_roster_character(
            self.identities, link.guild_id, link.static_id, connection=connection,
            pending_link_id=link.id if link.status == "pending" else None,
        )
        if (current is None or current.user_id != link.discord_user_id or current.binding_revision != link.binding_revision
                or current.is_secondary != (link.character_kind == "secondary")):
            return None
        return current.primary_identity

    async def _binding_is_current(self, connection: aiosqlite.Connection, link: RosterLink) -> bool:
        if not link.needs_first_binding:
            return await self.binding(link, connection=connection) is not None
        if link.character_kind != "primary":
            return False
        try:
            current = await self.check_pair(connection, link.static_id, link.discord_user_id, character_kind="primary")
        except RosterLinkConflict:
            return False
        if current is None:
            return link.binding_revision == 0
        return not current.verified and current.binding_revision == link.binding_revision

    async def role_dispatch_started(self, link: RosterLink) -> bool:
        if link.status != "pending" or link.guild_id != self.settings.guild_id:
            return False
        row = await self.database.fetchone(
            f"SELECT {_FIELDS} FROM majestic_roster_links "
            "WHERE guild_id=? AND id=? AND binding_revision=? AND status='pending' AND role_dispatch_started_at IS NOT NULL",
            (link.guild_id, link.id, link.binding_revision),
        )
        return row is not None and RosterLink(**dict(row)) == link

    async def begin_role_dispatch(self, link: RosterLink) -> int | None:
        if self.settings.shadow_mode or link.status != "pending" or link.guild_id != self.settings.guild_id:
            return None
        async with self.database.transaction() as connection:
            async with connection.execute(
                f"SELECT {_FIELDS} FROM majestic_roster_links WHERE guild_id=? AND id=? AND binding_revision=? "
                "AND status='pending' AND role_dispatch_started_at IS NULL",
                (link.guild_id, link.id, link.binding_revision),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None or RosterLink(**dict(row)) != link or not await self._binding_is_current(connection, link):
                return None
            # The timestamp also identifies this worker's reservation when a retry releases it.
            marker = time_ns()
            changed = await connection.execute(
                "UPDATE majestic_roster_links SET role_dispatch_started_at=? "
                "WHERE guild_id=? AND id=? AND binding_revision=? AND status='pending' AND role_dispatch_started_at IS NULL",
                (marker, link.guild_id, link.id, link.binding_revision),
            )
            return marker if changed.rowcount == 1 else None

    async def release_unstarted_role_dispatch(self, link: RosterLink, marker: int) -> bool:
        """Release the acquired reservation only when the family role request was never sent."""
        if link.status != "pending" or link.guild_id != self.settings.guild_id:
            return False
        async with self.database.transaction() as connection:
            parameters = (link.guild_id, link.id, link.binding_revision, marker)
            async with connection.execute(
                f"SELECT {_FIELDS} FROM majestic_roster_links WHERE guild_id=? AND id=? AND binding_revision=? "
                "AND status='pending' AND role_dispatch_started_at=?", parameters,
            ) as cursor:
                row = await cursor.fetchone()
            if row is None or RosterLink(**dict(row)) != link or not await self._binding_is_current(connection, link):
                return False
            changed = await connection.execute(
                "UPDATE majestic_roster_links SET role_dispatch_started_at=NULL "
                "WHERE guild_id=? AND id=? AND binding_revision=? AND status='pending' AND role_dispatch_started_at=?",
                parameters,
            )
            return changed.rowcount == 1

    async def require_current(self, link_id: str) -> RosterLink | None:
        link = await self.get(link_id)
        if link is None or link.status != "pending":
            return None
        if self.settings.shadow_mode:
            raise RosterLinkConflict("Привязка недоступна в безопасном режиме.")
        given_name = (await self.character(link.static_id)).split(maxsplit=1)[0]
        if given_name.casefold() != link.source_given_name.casefold():
            raise RosterLinkConflict("Имя в составе изменилось. Проверьте игрока и подтвердите привязку заново.")
        async with self.database.read_transaction() as connection:
            if not await self._binding_is_current(connection, link):
                raise RosterLinkConflict("Привязка изменилась после отправки. Выдача роли отменена.")
        return link if await self.get(link_id) == link else None

    async def finish(self, link: RosterLink, *, status: str, reason: str | None = None) -> bool:
        if status not in {"linked", "failed"} or link.guild_id != self.settings.guild_id:
            raise ValueError("invalid roster link result")
        async with self.database.transaction() as connection:
            if status == "linked" and not await self._binding_is_current(connection, link):
                status, reason = "failed", "binding_or_source_changed"
            changed = await connection.execute(
                "UPDATE majestic_roster_links SET status=?, reason=?, finished_at=? "
                "WHERE id=? AND guild_id=? AND static_id=? AND discord_user_id=? AND binding_revision=? AND status='pending'",
                (status, reason, int(datetime.now(UTC).timestamp()), link.id, link.guild_id,
                 link.static_id, link.discord_user_id, link.binding_revision),
            )
            if changed.rowcount != 1:
                return False
            if status == "linked":
                if link.needs_first_binding:
                    # The pending reservation and the published binding are exchanged in the same transaction.
                    try:
                        identity = await self.identities.approve_change(
                            connection, guild_id=link.guild_id, user_id=link.discord_user_id,
                            proposed_static_id=link.static_id, expected_static_id=link.static_id if link.binding_revision else None,
                            actor_user_id=link.actor_user_id, ticket_id=f"majestic-roster:{link.id}",
                            reason="Ручная привязка из подтверждённого состава Majestic",
                        )
                    except MemberIdentityConflict as exc:
                        raise RosterLinkConflict(str(exc)) from exc
                    await self.identities._save(connection, link.guild_id, link.discord_user_id, link.static_id,
                                                link.source_given_name, identity.proof)
                    await connection.execute(
                        "UPDATE majestic_roster_links SET binding_revision=? WHERE guild_id=? AND id=?",
                        (identity.binding_revision, link.guild_id, link.id),
                    )
                await record_access_change(self.database, link.guild_id, link.discord_user_id, connection=connection)
            return True
