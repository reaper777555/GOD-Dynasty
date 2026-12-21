"""Keep a disputed application separate from confirmed character ownership."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, Mapping

import aiosqlite

from .discord_access import AccessVersion, access_versions, record_access_change
from .majestic_roster_characters import resolve_roster_character
from .member_identity import MemberIdentityConflict, _application_identity
from . import member_transfer_review as review
from .member_return import _observe, _open, bind_return_application, is_truncated_visit, joined_key, record_return_exit

if TYPE_CHECKING:
    from .applications import ApplicationService
    from .db import Database
    from .member_identity import MemberIdentityStore


_REVIEWABLE = "'new','in_review','needs_info','interview'"


class IdentityTransferRequired(MemberIdentityConflict):
    """The reviewer needs to resolve an existing ownership claim before acceptance."""


class TransferAccessChanged(MemberIdentityConflict):
    """A gateway update arrived while the reviewed Discord state was being read."""


async def register_identity_transfer_claim(
    connection: aiosqlite.Connection, identities: MemberIdentityStore, *, guild_id: int,
    user_id: int, application_id: str, personal: Mapping[str, Any], discord_joined_at: str, now: datetime,
) -> bool:
    name, static_id = _application_identity(personal)
    joining = joined_key(discord_joined_at)
    if not name or static_id is None or joining is None or datetime.fromisoformat(joining)>now:
        return False
    old = await resolve_roster_character(identities, guild_id, static_id, connection=connection)
    if old is None or old.user_id == user_id:
        return False
    current = await identities.get(guild_id, user_id, connection=connection)
    if current is not None and (current.verified or current.static_id != static_id):
        return False
    await connection.execute(
        """INSERT INTO member_identity_transfer_claims
           (application_id,guild_id,static_id,old_user_id,new_user_id,old_binding_revision,old_secondary,new_joined_at,created_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (application_id, guild_id, static_id, old.user_id, user_id, old.binding_revision, old.is_secondary,
         joining, int(now.timestamp())),
    )
    return True


async def require_transferred_identity(connection: aiosqlite.Connection, application_id: str) -> None:
    if await (await connection.execute(
        "SELECT 1 FROM member_identity_transfer_claims WHERE application_id=? AND confirmed_at IS NULL", (application_id,),
    )).fetchone():
        raise IdentityTransferRequired(
            "Static ID уже связан с другим Discord. Роль не выдана. "
            "Откройте «Привязка Static ID» в заявке и проверьте владельца до переноса."
        )


async def identity_transfer_details(database: Database, guild_id: int, application_id: str) -> aiosqlite.Row | None:
    return await database.fetchone(
        """SELECT * FROM member_identity_transfer_claims WHERE guild_id=? AND application_id=?""", (guild_id, application_id),
    )


async def matches_transfer_visit(connection, claim, reported: str | None) -> bool:
    stored = claim["new_joined_at"]
    if reported and reported == stored:
        return True
    if not is_truncated_visit(reported, stored):
        return False
    return bool(await (await connection.execute(
        """SELECT 1 FROM member_return_memberships m
           JOIN member_return_cases c USING(guild_id,user_id)
           JOIN member_return_applications l ON l.case_id=c.case_id AND l.joined_at=c.current_joined_at
           WHERE m.guild_id=? AND m.user_id=? AND m.joined_at=? AND c.current_joined_at=m.joined_at
             AND c.closed_at IS NULL AND l.application_id=?""",
        (claim["guild_id"], claim["new_user_id"], stored, claim["application_id"]),
    )).fetchone())


async def confirm_identity_transfer(
    database: Database, identities: MemberIdentityStore, *, claim: aiosqlite.Row, expected_version: int,
    actor_id: int, evidence_note: str, candidate_joined_at: str, old_joined_at: str | None,
    verified_character_name: str, access_proof: dict[str, AccessVersion], now: datetime,
    applications: ApplicationService | None = None, manual_head: int | None = None,
) -> None:
    guild_id, old_user, new_user, static_id, application_id = (
        claim["guild_id"], claim["old_user_id"], claim["new_user_id"], claim["static_id"], claim["application_id"],
    )
    timestamp = int(now.timestamp())
    candidate_joined_at = joined_key(candidate_joined_at)
    if actor_id in (old_user, new_user) or not candidate_joined_at or not evidence_note.strip():
        raise MemberIdentityConflict("Заявка относится к другому входу или к аккаунту проверяющего.")
    if claim["old_secondary"]:
        raise MemberIdentityConflict("Этот Static ID закреплён за дополнительным персонажем. Подтвердите его отдельно.")
    async with database.transaction() as connection:
        if not await matches_transfer_visit(connection, claim, candidate_joined_at):
            raise MemberIdentityConflict("Кандидат сменил вход в Discord. Нужна повторная заявка.")
        accounts = tuple(map(str, (actor_id, old_user, new_user)))
        if access_proof != await access_versions(database, guild_id, accounts, connection=connection):
            raise TransferAccessChanged("Участник или полномочия изменились в Discord. Повторите сверку.")
        row = await (await connection.execute(
            f"""SELECT c.*,a.applicant_user_id,a.version FROM member_identity_transfer_claims c
                JOIN applications a USING(application_id) WHERE c.application_id=? AND a.status IN ({_REVIEWABLE})
                AND a.closed_at IS NULL AND a.redacted_at IS NULL""", (application_id,),
        )).fetchone()
        if (row is None or row["version"] != expected_version or row["applicant_user_id"] != new_user
                or any(row[key] != claim[key] for key in claim.keys())):
            raise MemberIdentityConflict("Карточка изменилась. Перезагрузите заявку.")
        if row["confirmed_at"] is not None:
            if manual_head is not None and applications is not None:
                _, detail = await review.manual_review(
                    connection, applications, application_id, expected_version + 1, static_id, None,
                    actor=actor_id, recheck=True,
                )
                if old_joined_at != detail["old_joined"] or manual_head < detail["journal_head"]:
                    raise MemberIdentityConflict(review.CHANGED)
                await applications._append_event(
                    connection, application_id=application_id, event_type=review.EVENT,
                    from_status=None, to_status=None, actor_user_id=actor_id, created_at=now,
                    detail={**detail, "application_version": expected_version, "journal_head": manual_head,
                            "private_note": evidence_note},
                )
            return
        old = await identities.resolve_static(guild_id, static_id, connection=connection)
        candidate = await identities.get(guild_id, new_user, connection=connection)
        if (old is None or old.user_id != old_user or old.binding_revision != row["old_binding_revision"]
                or (candidate is not None and (candidate.verified or candidate.static_id != static_id))):
            raise MemberIdentityConflict("Владелец Static ID или привязка кандидата изменились.")
        if await (await connection.execute(
            """SELECT 1 FROM majestic_roster_secondary_characters WHERE guild_id=? AND discord_user_id IN (?,?)
               UNION ALL SELECT 1 FROM majestic_roster_links WHERE guild_id=? AND status='pending'
                   AND (discord_user_id IN (?,?) OR static_id=?) LIMIT 1""",
            (guild_id, old_user, new_user, guild_id, old_user, new_user, static_id),
        )).fetchone():
            raise MemberIdentityConflict("Есть дополнительные персонажи или незавершённая привязка. Нужна отдельная сверка.")
        if await identities.has_static_reservation(connection, guild_id, old_user, static_id) or await identities.has_static_reservation(
            connection, guild_id, new_user, static_id,
        ):
            raise MemberIdentityConflict("Сначала завершите ожидающую выдачу роли.")
        if await (await connection.execute(
            f"""SELECT 1 FROM applications WHERE applicant_user_id=? AND closed_at IS NULL
                AND status IN ({_REVIEWABLE},'accepted_pending_role')""", (old_user,),
        )).fetchone():
            raise MemberIdentityConflict("На прежнем аккаунте есть активная заявка. Сначала закройте её.")
        source = await _open(connection, guild_id, old_user)
        game_exit = manual_head is not None and await review.confirmed_game_exit(connection, claim, source, old_joined_at)
        if (source is None or (old_joined_at is not None and not game_exit and (
            source.former_joined_at != old_joined_at or source.current_joined_at not in (None, old_joined_at)
        )) or (old_joined_at is None and source.current_joined_at is not None)):
            raise MemberIdentityConflict(
                "Выход старого аккаунта ещё не подтверждён. Проверьте снятие роли семьи "
                "или выход из Discord GOD, затем повторите перенос."
            )

        # Downgrading ownership preserves the old row and all history keyed to it.
        await connection.execute(
            """UPDATE member_identities SET proof='submitted',revision=revision+1,applied_revision=revision+1,
                      nickname_sync_result='applied',next_attempt=0,failure_count=0,changed_at=?
               WHERE guild_id=? AND user_id=?""", (timestamp, guild_id, old_user),
        )
        await connection.execute(
            "INSERT OR IGNORE INTO member_identity_legacy_conflicts VALUES (?,?,?)", (guild_id, old_user, timestamp),
        )
        approved = await identities.approve_change(
            connection, guild_id=guild_id, user_id=new_user, proposed_static_id=static_id,
            expected_static_id=candidate.static_id if candidate is not None else None, actor_user_id=actor_id,
            ticket_id=f"return-transfer:{application_id}", reason=evidence_note, verified_display_name=verified_character_name,
        )
        current = await _open(connection, guild_id, new_user)
        if current is None:
            await record_return_exit(
                connection, guild_id=guild_id, user_id=new_user, source_key=f"transfer:{application_id}",
                kind=source.exit_kind, exit_at=datetime.fromtimestamp(source.exit_at, now.tzinfo),
                actor_id=source.actor_id, reason=source.reason,
            )
        # REST already matched the original claim above. Keep the more precise
        # gateway observation when binding this same visit to a return case.
        membership = await (await connection.execute(
            "SELECT joined_at FROM member_return_memberships WHERE guild_id=? AND user_id=?",
            (guild_id, new_user),
        )).fetchone()
        if membership and is_truncated_visit(candidate_joined_at, membership["joined_at"]):
            candidate_joined_at = membership["joined_at"]
        current = await _observe(connection, guild_id, new_user, candidate_joined_at, now=now)
        if current is None or current.current_joined_at != candidate_joined_at or current.application_id not in (None, application_id):
            raise MemberIdentityConflict("Кандидат сменил вход в Discord. Нужна повторная заявка.")
        await connection.execute("UPDATE member_return_cases SET requires_leadership=1 WHERE case_id=?", (current.case_id,))
        if current.application_id is None:
            await bind_return_application(
                connection, guild_id, new_user, application_id, now,
                expected_case_id=current.case_id, expected_joined_at=candidate_joined_at,
            )
        await connection.execute(
            """UPDATE member_identity_transfer_claims SET confirmed_at=?,confirmed_by=?,source_case_id=?
               WHERE application_id=? AND confirmed_at IS NULL""", (timestamp, actor_id, source.case_id, application_id),
        )
        await record_access_change(database, guild_id, old_user, connection=connection)
        await record_access_change(database, guild_id, new_user, connection=connection)
        if manual_head is not None:
            if applications is None:
                raise MemberIdentityConflict(review.CHANGED)
            detail = await review.receipt(connection, claim, expected_version, approved.binding_revision,
                                          manual_head, source, current, old_joined_at)
            await applications._append_event(
                connection, application_id=application_id, event_type=review.EVENT,
                from_status=None, to_status=None, actor_user_id=actor_id, created_at=now, detail=detail,
            )
        if applications is not None:
            await applications._append_event(
                connection, application_id=application_id, event_type="identity_transfer_completed",
                from_status=None, to_status=None, actor_user_id=actor_id, created_at=now, detail=None,
            )
