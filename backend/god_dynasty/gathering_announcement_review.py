"""Acknowledge one archived, already-published announcement after a live Discord read."""

import asyncio
import json
from datetime import UTC, datetime

from aiohttp import ClientError, ClientTimeout, web

from . import web as core
from .gatherings import GATHERING_ANNOUNCEMENT_TOPIC
from .outbox import GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC


# Shared with the overview. No other terminal error or result delivery is reviewable.
REVIEWABLE = """g.status='saved' AND p.discord_message_id IS NOT NULL
    AND p.delivered_revision>0 AND p.delivered_revision<p.revision AND o.status='dead'
    AND o.last_error IN ('GatheringAnnouncementUnavailable: gathering announcement was removed from Discord',
                         'gathering announcement was removed from Discord')"""
RECEIPT = """EXISTS (SELECT 1 FROM web_audit_events a
    WHERE a.event_id='gathering_announcement_review:' || o.message_id || ':' || p.revision || ':' || p.discord_channel_id || ':' || p.discord_message_id
      AND a.action='gathering_announcement_reviewed' AND a.target_type='gathering' AND a.target_id=g.id)"""


async def _snapshot(conn, guild_id, gathering_id, revision):
    row = await (await conn.execute(f"""
        SELECT o.message_id, p.revision, p.discord_channel_id, p.discord_message_id, {RECEIPT} AS reviewed
        FROM family_gatherings g JOIN family_gathering_publications p ON p.gathering_id=g.id
        JOIN outbox o ON o.dedupe_key='gathering:' || g.id || ':announcement:' || p.revision
          AND o.topic IN (?,?) AND o.aggregate_type='gathering' AND o.aggregate_id=g.id
        WHERE g.guild_id=? AND g.id=? AND p.revision=? AND {REVIEWABLE}
    """, (GATHERING_ANNOUNCEMENT_TOPIC, GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC, guild_id, gathering_id, revision))).fetchone()
    if row is None:
        raise web.HTTPConflict(text="Состояние сбора изменилось. Обновите список.")
    return tuple(row)


async def _confirm_removed(context, channel_id, message_id):
    # Both identifiers come only from the stored first delivery receipt.
    if not (str(channel_id).isascii() and str(channel_id).isdecimal() and str(message_id).isascii()
            and str(message_id).isdecimal() and context.http_session and context.settings.discord_token):
        raise web.HTTPServiceUnavailable(text="Не удалось проверить карточку в Discord.")
    opts = dict(headers={"Authorization": f"Bot {context.settings.discord_token}"},
                timeout=ClientTimeout(total=4, connect=2), allow_redirects=False)
    try:
        async with context.http_session.get(f"{core.DISCORD_API}/channels/{channel_id}", **opts) as response:
            if response.status != 200:
                raise web.HTTPServiceUnavailable(text="Не удалось подтвердить доступ к каналу Discord.")
            channel = await core._safe_json(response)
            if (channel.get("id") != str(channel_id) or channel.get("guild_id") != str(context.settings.guild_id)
                    or channel.get("type") != 0):
                raise web.HTTPServiceUnavailable(text="Не удалось подтвердить канал этой семьи.")
        async with context.http_session.get(f"{core.DISCORD_API}/channels/{channel_id}/messages/{message_id}", **opts) as response:
            if response.status == 200:
                raise web.HTTPConflict(text="Карточка существует в Discord. Проверьте доставку объявления.")
            if response.status == 404 and (await core._safe_json(response)).get("code") == 10008:
                return
    except (ClientError, asyncio.TimeoutError) as error:
        raise web.HTTPServiceUnavailable(text="Discord не ответил. Исключение осталось открытым.") from error
    raise web.HTTPServiceUnavailable(text="Discord не подтвердил удаление сообщения. Исключение осталось открытым.")


async def review_announcement(request):
    from .gatherings_web import _access, _gathering_id, _reply, _version

    session, _ = await _access(request, write=True)
    gathering_id = _gathering_id(request)
    body = await core._read_json(request)
    if body.keys() != {"revision"}:
        raise web.HTTPBadRequest(text="Укажите текущую версию объявления.")
    revision = _version(body["revision"])
    ctx = core._ctx(request)
    params = (ctx.settings.guild_id, gathering_id, revision)
    async with ctx.database.read_transaction() as conn:
        snapshot = await _snapshot(conn, *params)
    outbox_id, _, channel_id, message_id, reviewed = snapshot
    if not reviewed:
        await _confirm_removed(ctx, channel_id, message_id)
        async with ctx.database.transaction() as conn:
            current = await _snapshot(conn, *params)
            if current[:4] != snapshot[:4]:
                raise web.HTTPConflict(text="Карточка сбора изменилась во время проверки.")
            await conn.execute("""
                INSERT INTO web_audit_events(event_id,actor_user_id,action,target_type,target_id,detail_json,created_at)
                VALUES (?,?,'gathering_announcement_reviewed','gathering',?,?,?) ON CONFLICT(event_id) DO NOTHING
            """, (f"gathering_announcement_review:{outbox_id}:{revision}:{channel_id}:{message_id}", str(session.user_id), gathering_id,
                  json.dumps({"guild_id": str(params[0]), "revision": revision, "outbox_id": outbox_id,
                              "channel_id": channel_id, "message_id": message_id, "discord_code": 10008}),
                  datetime.now(UTC).isoformat()))
    return _reply({"reviewed": True})
