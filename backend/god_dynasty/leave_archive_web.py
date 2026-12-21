"""Read-only views of the former leave channel, separate from live leave requests."""

from __future__ import annotations

import asyncio

from aiohttp import web

from . import web as core
from .family_leave_web import require_member, require_reviewer
from .leave_archive import LeaveArchive
from .security import PersonalDataError


_PRIVATE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


def _archive(request: web.Request) -> LeaveArchive:
    context = core._ctx(request)
    return LeaveArchive(context.database, context.settings)


async def _items(request: web.Request, *, staff: bool) -> web.Response:
    if staff:
        await require_reviewer(request)
    else:
        await require_member(request)
    try:
        archive = _archive(request)
        items = await archive.staff_items() if staff else await archive.history()
    except PersonalDataError:
        raise web.HTTPServiceUnavailable(text="Архив отпусков временно недоступен.") from None
    response = core._json_response({"ok": True, "items": items})
    response.headers.update(_PRIVATE)
    return response


async def archive(request: web.Request) -> web.Response:
    return await _items(request, staff=True)


async def history(request: web.Request) -> web.Response:
    return await _items(request, staff=False)


async def attachment(request: web.Request) -> web.Response:
    await require_reviewer(request)
    try:
        result = await _archive(request).attachment(request.match_info["message_id"], request.match_info["file_id"])
    except PersonalDataError:
        raise web.HTTPServiceUnavailable(text="Архив отпусков временно недоступен.") from None
    if result is None:
        raise web.HTTPNotFound(text="Изображение не найдено.")
    declared, body = result
    mime = declared.partition(";")[0].lower().strip()
    if mime not in ("image/png", "image/webp"):
        raise web.HTTPNotFound(text="Изображение не найдено.")
    detected = await asyncio.to_thread(core._detect_image, body)
    if not detected or detected[0] != mime:
        raise web.HTTPNotFound(text="Изображение не найдено.")
    return web.Response(body=body, content_type=mime, headers={
        **_PRIVATE,
        "Content-Disposition": f'inline; filename="leave-archive{detected[1]}"',
        "Content-Security-Policy": "default-src 'none'; sandbox; frame-ancestors 'none'",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Referrer-Policy": "no-referrer",
    })


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_get("/api/staff/leave/archive", archive, allow_head=False)
    router.add_get("/api/staff/leave/archive/{message_id}/{file_id}", attachment, allow_head=False)
    router.add_get("/api/me/leave/history", history, allow_head=False)
