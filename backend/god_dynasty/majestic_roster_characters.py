"""Resolve the verified game characters attached to one GOD Discord account."""

from __future__ import annotations

from dataclasses import dataclass

import aiosqlite

from .member_identity import MemberIdentity, MemberIdentityStore, normalize_static_id


@dataclass(frozen=True, slots=True)
class RosterCharacter:
    primary_identity: MemberIdentity
    static_id: str
    binding_changed_at: int
    is_secondary: bool = False
    link_id: str | None = None

    @property
    def guild_id(self) -> int:
        return self.primary_identity.guild_id

    @property
    def user_id(self) -> int:
        return self.primary_identity.user_id

    @property
    def binding_revision(self) -> int:
        return self.primary_identity.binding_revision

    @property
    def verified(self) -> bool:
        return self.primary_identity.verified


def _primary(identity: MemberIdentity) -> RosterCharacter:
    return RosterCharacter(identity, identity.static_id, identity.binding_changed_at)


def _secondary(identity: MemberIdentity, row: aiosqlite.Row) -> RosterCharacter:
    return RosterCharacter(
        identity, row["static_id"], max(identity.binding_changed_at, row["created_at"]),
        is_secondary=True, link_id=row["link_id"],
    )


async def resolve_roster_character(
    identities: MemberIdentityStore, guild_id: int, static_id: object, *,
    connection: aiosqlite.Connection | None = None, pending_link_id: str | None = None,
) -> RosterCharacter | None:
    static_id = normalize_static_id(static_id)
    if static_id is None:
        return None
    if connection is None:
        async with identities.database.read_transaction() as snapshot:
            return await resolve_roster_character(identities, guild_id, static_id, connection=snapshot,
                                                  pending_link_id=pending_link_id)

    identity = await identities.resolve_static(guild_id, static_id, connection=connection)
    if identity is not None and identity.verified:
        return _primary(identity)
    async with connection.execute(
        """
        SELECT s.static_id,s.discord_user_id,s.primary_binding_revision,s.created_at,s.link_id
        FROM majestic_roster_secondary_characters s JOIN majestic_roster_links l ON l.id=s.link_id
        WHERE s.guild_id=? AND s.static_id=? AND (l.status='linked' OR (l.status='pending' AND l.id=?))
        """, (guild_id, static_id, pending_link_id),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    identity = await identities.get(guild_id, row["discord_user_id"], connection=connection)
    if (identity is None or not identity.verified or identity.binding_revision != row["primary_binding_revision"]
            or identity.static_id == static_id):
        return None
    return _secondary(identity, row)


async def list_roster_characters(
    identities: MemberIdentityStore, guild_id: int, user_id: int, *, connection: aiosqlite.Connection | None = None,
) -> tuple[RosterCharacter, ...]:
    if connection is None:
        async with identities.database.read_transaction() as snapshot:
            return await list_roster_characters(identities, guild_id, user_id, connection=snapshot)

    identity = await identities.get(guild_id, user_id, connection=connection)
    if identity is None or not identity.verified:
        return ()
    async with connection.execute(
        """
        SELECT s.static_id,s.created_at,s.link_id
        FROM majestic_roster_secondary_characters s JOIN majestic_roster_links l ON l.id=s.link_id
        WHERE s.guild_id=? AND s.discord_user_id=? AND s.primary_binding_revision=? AND s.static_id<>? AND l.status='linked'
        ORDER BY s.static_id
        """, (guild_id, user_id, identity.binding_revision, identity.static_id),
    ) as cursor:
        secondaries = await cursor.fetchall()
    return (_primary(identity),) + tuple(_secondary(identity, row) for row in secondaries)
