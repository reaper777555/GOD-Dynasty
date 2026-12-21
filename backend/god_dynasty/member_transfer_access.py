"""Scoped role revocation for the old Discord account on a reviewed GOD transfer."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

from aiohttp import ClientError, ClientTimeout, web

from . import web as core
from .discord_access import DiscordUnavailable, record_access_change
from .member_return import _open, is_truncated_visit, record_return_exit


RETRY = "Перенос не завершён. Нажмите «Проверить снова», чтобы сверить оставшиеся роли."
PROTECTED = "Этот аккаунт защищён. Автоматически менять его доступ нельзя."
CHANGED = "Данные заявки или роли изменились. Обновите заявку и сверьте аккаунты."


@dataclass(frozen=True)
class Revocation:
    visit: str | None


async def _membership(conn, guild, user):
    return await (await conn.execute(
        "SELECT joined_at,family_confirmed FROM member_return_memberships WHERE guild_id=? AND user_id=?",
        (guild, user),
    )).fetchone()


async def matching_exit(conn, guild, old, application_id):
    source = await _open(conn, guild, old.user_id)
    if source and old.state == "absent" and source.current_joined_at is None:
        return True, None
    if source and old.joined:
        former = source.former_joined_at
        if source.current_joined_at in (None, former) and (
            former == old.joined or (source.source_key == f"transfer-fq:{application_id}"
                                     and is_truncated_visit(old.joined, former))
        ):
            return True, former
    return False, old.joined


async def plan(context, conn, claim, old, exited):
    """Only proven prior family access can yield a new role-loss receipt."""
    settings = context.settings
    guild = settings.guild_id
    if not old.roles and exited:
        return None, None
    if not settings.discord_enabled or not settings.discord_token or not getattr(context.discord, "session", None):
        return None, "Бот не может подтвердить выход старого аккаунта. Повторите проверку позже."
    if old.user_id in (settings.majestic_recovery_owner_id, settings.discord_client_id, settings.guild_id):
        return None, PROTECTED
    # Recruit is an explicit removable family role. Staff and support rights outside it are protected.
    protected = (settings.staff_role_ids - settings.recruiter_role_ids) | settings.leadership_role_ids | (
        settings.tech_support_agent_role_ids | settings.economy_admin_role_ids
    )
    if set(old.roles) - (settings.majestic_removable_family_role_ids - protected):
        return None, PROTECTED
    if not exited and await _open(conn, guild, old.user_id):
        return None, "Старый аккаунт сменил вход в Discord. Сверьте его в разделе «Проверки выходов»."
    previous = await _membership(conn, guild, old.user_id)
    visit = old.joined
    if previous:
        stored = previous["joined_at"]
        if old.state == "absent" or is_truncated_visit(visit, stored):
            visit = stored
        elif stored != visit:
            return None, CHANGED
    if not exited and settings.member_role_id not in old.roles and not (previous and previous["family_confirmed"]):
        return None, "Не найден подтверждённый выход прежнего участника. Проверьте его в «Проверках выходов»."
    if visit and int(datetime.fromisoformat(visit).timestamp()) > claim["created_at"]:
        return None, "Старый аккаунт повторно вошёл после заявки. Сверьте владельца и запросите новую анкету."
    return Revocation(visit), None


async def hierarchy(context, old, new, actor, actor_roles):
    """Check bot authority and protect the server owner, staff, and higher-ranking accounts."""
    discord, settings = context.discord, context.settings
    guild = str(settings.guild_id)
    headers = {"Authorization": f"Bot {settings.discord_token}"}
    try:
        async with asyncio.timeout(6):
            info, operator = await asyncio.gather(
                discord._get_json(f"/guilds/{guild}", headers, timeout=discord._member_timeout),
                discord.member_for(str(settings.discord_client_id)),
            )
        owner = int(info["owner_id"])
        if (info["id"] != guild or owner <= 0 or operator["user"].get("bot") is not True
                or operator["user"]["id"] != str(settings.discord_client_id)):
            raise ValueError
        if owner in (old.user_id, new.user_id):
            return PROTECTED
        if not old.roles:
            return None
        rows = {int(r["id"]): r for r in info["roles"]}
        bot_roles = core._discord_member_roles(operator)
        manage = (1 << 28) | (1 << 3)
        if not any(int(rows[r]["permissions"]) & manage for r in bot_roles):
            return "Боту GOD нужно право «Управлять ролями»."
        if any(rows[r]["managed"] or int(rows[r]["permissions"]) & (manage | (1 << 5)) for r in old.roles):
            return PROTECTED
        top = max(int(rows[r]["position"]) for r in old.all_roles)
        if max(int(rows[r]["position"]) for r in bot_roles) <= top:
            return "Роль бота GOD должна быть выше ролей прежнего аккаунта."
        if actor != owner and actor not in settings.superadmin_user_ids:
            if max((int(rows[r]["position"]) for r in actor_roles & settings.leadership_role_ids if r in rows),
                   default=-1) <= max(int(rows[r]["position"]) for r in old.roles):
                return "Для переноса нужен руководитель с ролью выше снимаемых ролей."
    except (DiscordUnavailable, ClientError, OSError, TimeoutError, KeyError, TypeError, ValueError, AttributeError):
        return "Не удалось проверить права бота GOD. Нажмите «Проверить снова»."
    return None


async def authorize(context, claim, version, actor, note, old, approval):
    """Record the exact plan before Discord writes. A restart can then recover a lost role response."""
    guild = context.settings.guild_id
    now = datetime.now(UTC)
    async with context.database.transaction() as conn:
        current = await (await conn.execute(
            """SELECT c.*,a.version FROM member_identity_transfer_claims c JOIN applications a USING(application_id)
               WHERE c.application_id=? AND c.guild_id=? AND c.new_user_id=a.applicant_user_id
               AND a.closed_at IS NULL AND a.redacted_at IS NULL AND a.status IN ('new','in_review','interview','needs_info')""",
            (claim["application_id"], guild),
        )).fetchone()
        if not current or current["version"] != version or any(current[k] != claim[k] for k in claim.keys()):
            raise web.HTTPConflict(text=CHANGED)
        if context.settings.member_role_id in old.roles:
            await conn.execute(
                """INSERT INTO member_return_memberships(guild_id,user_id,joined_at,family_confirmed)
                   VALUES (?,?,?,1) ON CONFLICT(guild_id,user_id) DO UPDATE SET family_confirmed=1
                   WHERE joined_at=excluded.joined_at""", (guild, old.user_id, approval.visit),
            )
        await context.application_service._append_event(
            conn, application_id=claim["application_id"], event_type="identity_transfer_requested",
            from_status=None, to_status=None, actor_user_id=actor, created_at=now,
            detail={"old": str(old.user_id), "roles": list(map(str, old.roles)), "reason": note},
        )


async def remove_roles(context, claim, actor, old, read_account, revalidate):
    """Remove exactly the reviewed set, FQ last. Never replace the member's whole role list."""
    settings = context.settings
    remaining = set(old.roles)
    result = old
    for role in sorted(old.roles, key=lambda r: (r == settings.member_role_id, r)):
        _, current = await asyncio.gather(revalidate(), read_account())
        if (current.joined != old.joined or current.state != "blocked" or set(current.roles) != remaining
                or current.all_roles != old.all_roles - (set(old.roles) - remaining)):
            raise web.HTTPConflict(text=RETRY)
        url = f"{core.DISCORD_API}/guilds/{settings.guild_id}/members/{old.user_id}/roles/{role}"
        reason = f"GOD: Discord transfer {claim['application_id']} approved by {actor}"
        headers = {"Authorization": f"Bot {settings.discord_token}", "X-Audit-Log-Reason": quote(reason, safe="")}
        status = None
        try:
            async with context.discord.session.delete(
                url, headers=headers, timeout=ClientTimeout(total=5), allow_redirects=False,
            ) as response:
                status = response.status
        except (ClientError, TimeoutError, OSError):
            pass  # The DELETE may have succeeded even if the HTTP response was lost.
        await record_access_change(context.database, settings.guild_id, old.user_id)
        result = await read_account()
        remaining.remove(role)
        if (result.joined != old.joined or result.state not in ("clear", "blocked")
                or set(result.roles) != remaining):
            if status == 403:
                raise web.HTTPConflict(text="Discord не разрешил боту снять роль. Проверьте права и порядок ролей GOD. " + RETRY)
            raise web.HTTPConflict(text=RETRY)
    return result


async def receipt(context, claim, actor, old, approval):
    """Persist actual loss independently of the final identity transaction, including partial failures."""
    guild = context.settings.guild_id
    now = datetime.now(UTC)
    async with context.database.transaction() as conn:
        previous = await _membership(conn, guild, old.user_id)
        if previous and previous["joined_at"] != approval.visit:
            raise web.HTTPConflict(text=CHANGED)
        exited, _ = await matching_exit(conn, guild, old, claim["application_id"])
        if not exited:
            if await _open(conn, guild, old.user_id) or not previous or not previous["family_confirmed"]:
                raise web.HTTPConflict(text=CHANGED)
            case = await record_return_exit(
                conn, guild_id=guild, user_id=old.user_id, source_key=f"transfer-fq:{claim['application_id']}",
                kind="discord_departure" if old.state == "absent" else "fq_removed",
                exit_at=now, former_joined_at=approval.visit, actor_id=actor,
                reason="Перенос Discord по заявке GOD",
            )
            if case is None:
                raise web.HTTPConflict(text=RETRY)
        await record_access_change(context.database, guild, old.user_id, connection=conn)
        await context.application_service._append_event(
            conn, application_id=claim["application_id"], event_type="identity_access_removed",
            from_status=None, to_status=None, actor_user_id=actor, created_at=now, detail=None,
        )
