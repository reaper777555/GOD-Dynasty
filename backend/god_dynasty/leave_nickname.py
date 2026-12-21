"""Render approved family leave only on Discord, never in the stored alias."""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

from .db import Database
from .family_leave import active_leaves
from .member_identity import MemberIdentity, split_legacy_nickname


_MARKER = re.compile(r" INACTIVE(?: [0-9]{2}\.[0-9]{2})?$")


def has_leave_marker(nickname: str | None) -> bool:
    # Delayed gateway events and old roster entries may outlive the request.
    return bool(nickname and " INACTIVE" in nickname and _MARKER.search(split_legacy_nickname(nickname)[0]))


def family_nickname(identity: MemberIdentity, leave: dict | None) -> str:
    """Use only a matching row from active_leaves, which checks approval and the time window."""
    if (not leave or leave["kind"] != "leave" or not identity.verified
            or leave["user_id"] != str(identity.user_id) or leave["static_id"] != identity.static_id
            or leave["binding_revision"] != identity.binding_revision):
        return identity.nickname
    marker = " INACTIVE"
    if leave["ends_at"] is not None:
        last_day = datetime.fromtimestamp(leave["ends_at"] - 1, ZoneInfo("Europe/Moscow"))
        marker += last_day.strftime(" %d.%m")
    suffix = f"{marker} · #{identity.static_id}"
    name = (identity.display_name or "Участник GOD").encode("utf-16-le")
    truncated = name[:2 * (32 - len(suffix))].decode("utf-16-le", errors="ignore").rstrip()
    return f"{truncated}{suffix}"


async def current_family_nickname(database: Database, identity: MemberIdentity) -> str:
    if not identity.verified:
        return identity.nickname
    active = await active_leaves(database, identity.guild_id, user_id=identity.user_id)
    return family_nickname(identity, active.get(identity.user_id))
