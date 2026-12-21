"""Send queued web interview invitations through the Discord bot."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import aiohttp
import discord

from .application_interview import (
    INTERVIEW_REQUEST_STATUSES, WebInterviewRejected, WebInterviews, interview_dispatch_record, interview_voice_allowed,
)
from .bot import CoreServicesAdapter, GodDynastyBot, _ApplicationDecisionAccessDenied
from .outbox import OutboxMessage


class WebInterviewRechecking(RuntimeError):
    """The worker needs another Discord history read to confirm a send."""


async def _delivery_context(bot: GodDynastyBot, guild: discord.Guild, application: Any,
                            payload: dict[str, Any]) -> tuple[Any, Any, Any]:
    if (bot.settings.shadow_mode or application is None or application.redacted_at is not None
            or application.applicant_user_id == payload["actor_user_id"]
            or application.applicant_user_id != payload["applicant_user_id"] or application.closed_at is not None
            or application.status not in INTERVIEW_REQUEST_STATUSES or application.version != payload["version"]):
        raise WebInterviewRejected("application_changed")
    try:
        await bot._require_application_decision_actor(guild, payload["actor_user_id"], application.application_id)
    except _ApplicationDecisionAccessDenied as exc:
        raise WebInterviewRejected("actor_access_changed") from exc
    try:
        async with asyncio.timeout(6):
            voice = await guild.fetch_channel(payload["voice_channel_id"])
    except (discord.NotFound, discord.Forbidden) as exc:
        raise WebInterviewRejected("voice_unavailable") from exc
    if (not isinstance(voice, (discord.VoiceChannel, discord.StageChannel)) or voice.guild.id != guild.id
            or voice.id != payload["voice_channel_id"]
            or not interview_voice_allowed(bot.settings, voice.id, voice.name, voice.category_id)):
        raise WebInterviewRejected("voice_unavailable")
    try:
        async with asyncio.timeout(8):
            member = await guild.fetch_member(payload["applicant_user_id"])
    except discord.NotFound as exc:
        raise WebInterviewRejected("applicant_unavailable") from exc
    if member.id != payload["applicant_user_id"] or member.bot:
        raise WebInterviewRejected("applicant_unavailable")
    permissions = voice.permissions_for(member)
    if not permissions.view_channel or not permissions.connect:
        raise WebInterviewRejected("voice_access_denied")
    try:
        async with asyncio.timeout(8):
            ticket = await bot._verified_application_ticket(guild, application, detect_moved_ticket=True)
            card = await bot._find_application_review_message(ticket, application.application_id, history_limit=50) if ticket is not None else None
    except (discord.NotFound, discord.Forbidden, PermissionError) as exc:
        raise WebInterviewRejected("ticket_unavailable") from exc
    if ticket is None or card is None:
        raise WebInterviewRejected("ticket_unavailable")
    return voice, member, ticket


async def _reconcile(bot: GodDynastyBot, guild: discord.Guild, application: Any, message_id: str,
                     route: str, record: dict[str, Any], applicant_id: int) -> dict[str, Any]:
    channel_id = record["channel_id"]
    started_at = datetime.fromisoformat(record["started_at"])
    checks = record.get("checks", 0) + 1
    if (application is None or application.redacted_at is not None
            or application.applicant_user_id != applicant_id):
        return {"status": "uncertain"}
    try:
        async with asyncio.timeout(12):
            if route == "dm":
                destination = await bot.fetch_channel(channel_id)
                if getattr(destination, "id", None) != channel_id or not bot._interview_dm_matches(destination, applicant_id):
                    return {"status": "uncertain"}
            else:
                destination = await bot._verified_application_ticket(guild, application, expected_channel_id=channel_id)
                if destination is None:
                    return {"status": "uncertain"}
            status, receipt = await bot._read_interview_receipt(destination, message_id, route, started_at)
            if status == "sent":
                return {"status": "sent", "message_id": receipt}
    except (discord.Forbidden, discord.NotFound, PermissionError):
        return {"status": "uncertain"}
    except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError):
        pass
    return {**record, "checks": checks} if checks < 3 else {"status": "uncertain"}


async def deliver_web_interview(bot: GodDynastyBot, guild: discord.Guild, message: OutboxMessage) -> int:
    if not isinstance(bot.services, CoreServicesAdapter) or not isinstance(message, OutboxMessage):
        raise RuntimeError("GOD web interview delivery service is unavailable")
    if bot.event_timeline is None:
        raise RuntimeError("GOD web interview audit service is unavailable")
    payload = dict(message.payload)
    required = {"guild_id", "actor_user_id", "applicant_user_id", "version", "voice_channel_id"}
    if (message.aggregate_type != "application" or not message.aggregate_id or not message.lock_token
            or not required <= payload.keys() <= required | {"dm", "ticket", "started_at", "reason"}
            or any(type(payload[key]) is not int or payload[key] <= 0 for key in required)
            or payload["guild_id"] != guild.id or guild.id != bot.settings.guild_id):
        raise ValueError("GOD web interview request identity is invalid")

    store = WebInterviews(bot.services.outbox, guild.id)
    if "started_at" not in payload:
        payload["started_at"] = discord.utils.utcnow().isoformat()
        await store.update(message, payload)
    applicant_id = payload["applicant_user_id"]
    application = await bot.services.applications.get(message.aggregate_id)
    pending = [route for route in ("dm", "ticket") if route not in payload]

    for route in ("dm", "ticket"):
        if payload.get(route, {}).get("status") == "dispatching":
            payload[route] = await _reconcile(bot, guild, application, message.message_id, route, payload[route], applicant_id)
            await store.update(message, payload)

    if pending:
        try:
            voice, member, ticket = await _delivery_context(bot, guild, application, payload)
            for route in pending:
                if route == "dm":
                    try:
                        async with asyncio.timeout(8):
                            destination = await member.create_dm()
                    except discord.Forbidden:
                        payload[route] = {"status": "blocked"}
                        await store.update(message, payload)
                        continue
                    except (discord.HTTPException, discord.RateLimited, OSError, aiohttp.ClientError):
                        payload[route] = {"status": "unavailable"}
                        await store.update(message, payload)
                        continue
                    if not bot._interview_dm_matches(destination, applicant_id):
                        raise WebInterviewRejected("applicant_unavailable")
                    text = "📞 Вас пригласили на обзвон в GOD Dynasty. Откройте голосовой канал и нажмите «Подключиться»."
                    mentions = discord.AllowedMentions.none()
                else:
                    if len(pending) == 2:
                        application = await bot.services.applications.get(message.aggregate_id)
                        voice, member, ticket = await _delivery_context(bot, guild, application, payload)
                    permissions = ticket.permissions_for(member)
                    if not permissions.view_channel or not permissions.read_message_history:
                        raise WebInterviewRejected("ticket_unavailable")
                    destination = ticket
                    text = f"📞 {member.mention}, вас приглашают на обзвон в {voice.mention}."
                    mentions = discord.AllowedMentions(users=[member], roles=False, everyone=False, replied_user=False)

                try:
                    await bot._require_application_decision_actor(guild, payload["actor_user_id"], message.aggregate_id)
                except _ApplicationDecisionAccessDenied as exc:
                    raise WebInterviewRejected("actor_access_changed") from exc
                checkpoint = {**payload, route: interview_dispatch_record(destination.id)}
                await store.update(message, checkpoint, before_dispatch=True)
                payload = checkpoint
                status, delivered_id = await bot._send_application_interview_invitation(
                    destination, text, voice_url=voice.jump_url, allowed_mentions=mentions,
                    marker_url=bot._interview_receipt_url(message.message_id, route),
                )
                if status != "uncertain":
                    payload[route] = {"status": status, "message_id": delivered_id}
                    await store.update(message, payload)
        except WebInterviewRejected as exc:
            payload["reason"] = str(exc)
            for route in pending:
                payload.setdefault(route, {"status": "skipped"})
            await store.update(message, payload)

    if any(payload[route]["status"] == "dispatching" for route in ("dm", "ticket")):
        raise WebInterviewRechecking("GOD interview delivery awaits history confirmation")
    dm, ticket = payload["dm"], payload["ticket"]
    await bot.event_timeline.record_application_interview(
        guild_id=guild.id, event_id=message.message_id, occurred_at=datetime.fromisoformat(payload["started_at"]),
        actor_user_id=payload["actor_user_id"], subject_user_id=applicant_id, application_id=message.aggregate_id,
        channel_id=payload["voice_channel_id"], dm_delivery=dm["status"], ticket_delivery=ticket["status"],
        dm_message_id=dm.get("message_id"), ticket_message_id=ticket.get("message_id"), surface="web",
    )
    return ticket.get("message_id") or dm.get("message_id") or 0
