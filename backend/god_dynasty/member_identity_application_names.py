"""Read the explicit personal name component of an accepted application for a nickname."""

from __future__ import annotations

import asyncio
import json
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import aiosqlite

from .db import Database
from .security import PersonalDataCipher, PersonalDataError

if TYPE_CHECKING:
    from .member_identity import MemberIdentity


_MAX_PREVIEW_BYTES = 4 * 1024
_MAX_APPLICATION_BYTES = 24 * 1024 * 1024
_MAX_NAME_UNITS = 24
_NAME_JOINERS = re.compile(r"[-'’]")
_PLACEHOLDERS = frozenset({
    "аноним", "имя", "игрок", "нет", "неизвестно", "неуказано", "скрыто", "тест",
    "anonymous", "name", "none", "null", "player", "test", "unknown", "unset",
})


@dataclass(frozen=True, slots=True)
class SelectedApplicationName:
    application_id: str
    first_name: str = field(repr=False)


def _normalize_first_name(value: object) -> str | None:
    if not isinstance(value, str) or any(unicodedata.category(char).startswith("C") for char in value):
        return None
    name = unicodedata.normalize("NFC", value).strip()
    if not name or len(name.encode("utf-16-le")) > 2 * _MAX_NAME_UNITS or name.casefold() in _PLACEHOLDERS:
        return None
    for part in _NAME_JOINERS.split(name):
        if not part or not unicodedata.category(part[0]).startswith("L") or any(
            unicodedata.category(char)[0] not in {"L", "M"} for char in part
        ):
            return None
    return name


def _application_name_data(cipher: PersonalDataCipher, blob: bytes | str | None) -> tuple[str | None, str | None]:
    from .member_identity import normalize_static_id

    if not isinstance(blob, (bytes, str)):
        return None, None
    try:
        personal = cipher.decrypt_mapping(blob)
    except (PersonalDataError, UnicodeError, RecursionError):
        return None, None
    answers = personal.get("answers", personal)
    if not isinstance(answers, dict):
        return None, None
    static_id = normalize_static_id(answers.get("static_id"))
    if answers is not personal and "static_id" in personal and normalize_static_id(personal["static_id"]) != static_id:
        return None, None
    first_names = [
        _normalize_first_name(answers[field_name]) for field_name in ("irl_name", "real_name")
        if field_name in answers and answers[field_name] not in (None, "")
    ]
    if not first_names or None in first_names or len(set(first_names)) != 1:
        return static_id, None
    return static_id, first_names[0]


async def _read_original_name(
    connection: aiosqlite.Connection, cipher: PersonalDataCipher, *, application_id: str, user_id: int,
) -> tuple[str | None, str | None]:
    async with connection.execute(
        """
        SELECT encrypted_personal_blob FROM applications
        WHERE application_id=? AND applicant_user_id=? AND status='accepted' AND redacted_at IS NULL
            AND length(encrypted_personal_blob) BETWEEN 1 AND ?
        """,
        (application_id, user_id, _MAX_APPLICATION_BYTES),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None, None
    return await asyncio.to_thread(_application_name_data, cipher, row["encrypted_personal_blob"])


async def latest_review_application_name(
    connection: aiosqlite.Connection, cipher: PersonalDataCipher, *, user_id: int,
) -> str | None:
    """Reuse the same account's accepted personal name after a separately verified Static ID change."""
    async with connection.execute(
        """SELECT application_id FROM applications WHERE applicant_user_id=? AND status='accepted'
           ORDER BY closed_at DESC,submitted_at DESC,application_id DESC LIMIT 1""",
        (user_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        return None
    static_id, name = await _read_original_name(connection, cipher, application_id=row["application_id"], user_id=user_id)
    return name if static_id is not None else None


async def application_first_names(
    database: Database, cipher: PersonalDataCipher, *, guild_id: int, identities: Sequence[MemberIdentity],
) -> dict[int, SelectedApplicationName]:
    """Select names for verified bindings in the configured application guild. The caller controls publication."""
    requested = {
        identity.user_id: (identity.static_id, identity.binding_revision)
        for identity in identities if identity.guild_id == guild_id and identity.verified
    }
    if not requested:
        return {}
    bindings = json.dumps([(user_id, static_id, revision) for user_id, (static_id, revision) in requested.items()])
    selected: dict[int, SelectedApplicationName] = {}
    decided: set[int] = set()
    async with database.read_transaction() as connection, connection.execute(
        """
        SELECT a.application_id, a.applicant_user_id, a.redacted_at, p.encrypted_preview IS NOT NULL AS has_preview,
            CASE WHEN length(p.encrypted_preview) BETWEEN 1 AND ? THEN p.encrypted_preview END AS preview
        FROM json_each(?) AS requested
        JOIN member_identities AS i ON i.guild_id=? AND i.user_id=json_extract(requested.value,'$[0]')
            AND i.static_id=json_extract(requested.value,'$[1]') AND i.binding_revision=json_extract(requested.value,'$[2]')
            AND i.proof IN ('accepted', 'roster', 'admin')
        JOIN applications AS a ON a.applicant_user_id=i.user_id AND a.status='accepted'
        LEFT JOIN application_archive_previews AS p ON p.application_id=a.application_id
        ORDER BY a.applicant_user_id, a.closed_at DESC, a.submitted_at DESC, a.application_id DESC
        """,
        (_MAX_PREVIEW_BYTES, bindings, guild_id),
    ) as rows:
        async for row in rows:
            user_id = row["applicant_user_id"]
            if user_id in decided:
                continue
            static_id, _revision = requested[user_id]
            application_id = str(row["application_id"])
            if row["redacted_at"] is not None:
                # An erased form cannot establish that an older accepted answer is still current.
                decided.add(user_id)
                continue
            if row["has_preview"]:
                preview_id, _ = _application_name_data(cipher, row["preview"])
                if preview_id is None:
                    decided.add(user_id)
                    continue
                if preview_id != static_id:
                    continue
            original_id, name = await _read_original_name(connection, cipher, application_id=application_id, user_id=user_id)
            if not row["has_preview"] and original_id is not None and original_id != static_id:
                continue
            decided.add(user_id)
            if original_id == static_id and name is not None:
                selected[user_id] = SelectedApplicationName(application_id, name)
    return selected
