"""Private leader queue and decisions for the shared Majestic departure reviews."""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from contextlib import nullcontext
from datetime import UTC, datetime
from sqlite3 import OperationalError

from aiohttp import web

from . import web as core
from .departure_accounting import departure_accounting_details
from .discord_access import can_review_family_departure
from .majestic_departure_review import (
    DEPARTURE_REVIEW_API_PATH, ROSTER_ROLE_RECEIPT_PREFIX, DepartureReview, DepartureReviewStore, binding_key,
)
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_roster_characters import list_roster_characters


_PAGE_SIZE = 50
_MAX_ID = (1 << 63) - 1
_ROLE_RESULTS = {"applied", "already_clear", "partial", "other_character_remains", "discord_hierarchy"}


def _reply(payload: dict) -> web.Response:
    response = core._json_response({"ok": True, **payload})
    response.headers["Cache-Control"] = "private, no-store"
    return response


async def _access(request: web.Request, *, write: bool = False) -> tuple[int, int, DepartureReviewStore]:
    session = await (core._require_csrf(request) if write else core._require_login(request))
    context = core._ctx(request)
    settings = context.settings
    actor = int(session.user_id)
    roles = await core._fresh_roles(request, session)
    if not can_review_family_departure(settings, actor, roles):
        raise web.HTTPForbidden(text="Проверки выходов доступны руководству GOD.")
    if write and settings.shadow_mode:
        raise web.HTTPConflict(text="Решения по выходам недоступны в безопасном режиме.")
    identities = getattr(context.application_service, "identities", None) if write else None
    if write and identities is None:
        raise web.HTTPServiceUnavailable(text="Не удалось подтвердить привязку участника. Повторите попытку.")
    return settings.guild_id, actor, DepartureReviewStore(
        context.database, snapshot_path=settings.majestic_family_snapshot_path,
        identities=identities,
    )


def _id(value: str) -> int:
    if 0 < len(value) <= 19 and value.isascii() and value.isdecimal() and 0 < int(value) <= _MAX_ID:
        return int(value)
    raise web.HTTPBadRequest(text="Некорректный номер проверки выхода.")


def _name(*candidates: str | None, static_id: str | None = None) -> str | None:
    for value in candidates:
        if value:
            name = core._nickname(value, static_id, fallback="")
            if name and not name.strip("#№<>@! ").isdecimal():
                return name
    return None


def _timestamp(value: str | None) -> int | None:
    if not value:
        return None
    try:
        timestamp = datetime.fromisoformat(value)
        return int(timestamp.timestamp()) if timestamp.utcoffset() is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _payload(review: DepartureReview, context: dict, decisions: list[dict]) -> dict:
    role_result = context.get("role_result")
    role_checked = context.get("role_checked_at")
    blocked_roles = context.get("blocked_roles")
    roster_checked = context.get("roster_checked_at")
    if roster_checked and (role_result not in _ROLE_RESULTS or not role_checked or roster_checked >= role_checked):
        role_result = context["roster_role_result"]
        role_checked = roster_checked
        blocked_roles = 0
    role_checked_at = _timestamp(role_checked)
    role_update = None
    if (review.status == "departure" and role_checked_at is not None and role_checked_at >= review.updated_at
            and role_result in _ROLE_RESULTS):
        role_update = {"result": role_result, "checked_at": role_checked_at, "blocked_roles": blocked_roles}
    member_name = _name(context.get("member_nick"), context.get("member_profile"),
                        context.get("member_identity"), review.display_name, static_id=review.static_id)
    return {
        "review_id": review.review_id,
        "user_id": str(review.user_id),
        "display_name": _name(review.display_name, member_name, static_id=review.static_id),
        "member_name": member_name,
        "static_id": review.static_id,
        "source": review.source,
        "status": review.status,
        "first_missing_at": review.first_missing_at,
        "opened_at": review.opened_at,
        "updated_at": review.updated_at,
        "revision": review.revision,
        "resolved_by": str(review.resolved_by) if review.resolved_by is not None else None,
        "resolver_name": _name(context.get("resolver_nick"), context.get("resolver_profile"), context.get("resolver_identity")),
        "journal_at": context.get("journal_at"),
        "decisions": decisions,
        "role_update": role_update,
    }


async def _payloads(request: web.Request, reviews: list[DepartureReview]) -> list[dict]:
    if not reviews:
        return []
    db = core._ctx(request).database
    parameters = {
        "guild_id": reviews[0].guild_id, "review_ids": json.dumps([review.review_id for review in reviews]),
        "roster_prefix": ROSTER_ROLE_RECEIPT_PREFIX,
    }
    try:
        details = await db.fetchall(
            """
            SELECT r.review_id, r.revision, member.display_name AS member_profile, resolver.display_name AS resolver_profile,
                   member_seen.display_name AS member_nick, resolver_seen.display_name AS resolver_nick,
                   member_identity.display_name AS member_identity, resolver_identity.display_name AS resolver_identity,
                   m.occurred_at AS journal_at, m.result AS role_result, m.blocked_roles, effect.occurred_at AS role_checked_at,
                   roster.occurred_at AS roster_checked_at, json_extract(roster.facts_json, '$.reason_code') AS roster_role_result
            FROM majestic_departure_reviews r
            LEFT JOIN member_profiles member ON member.user_id=CAST(r.user_id AS TEXT)
            LEFT JOIN member_profiles resolver ON resolver.user_id=CAST(r.resolved_by AS TEXT)
            LEFT JOIN family_member_observations member_seen ON member_seen.user_id=r.user_id
            LEFT JOIN family_member_observations resolver_seen ON resolver_seen.user_id=r.resolved_by
            LEFT JOIN member_identities member_identity ON member_identity.guild_id=r.guild_id
                AND member_identity.user_id=r.user_id AND member_identity.proof!='submitted'
            LEFT JOIN member_identities resolver_identity ON resolver_identity.guild_id=r.guild_id
                AND resolver_identity.user_id=r.resolved_by AND resolver_identity.proof!='submitted'
            LEFT JOIN majestic_membership_events m ON m.guild_id=r.guild_id AND m.source_ordinal=r.source_ordinal
                AND m.user_id=r.user_id AND m.static_id=r.static_id AND m.action IN ('left','removed')
            LEFT JOIN event_timeline effect ON effect.guild_id=CAST(r.guild_id AS TEXT) AND effect.source='discord'
                AND effect.source_id='majestic-family-departure:' || m.source_ordinal
                AND effect.subject_user_id=CAST(r.user_id AS TEXT)
                AND effect.kind IN ('family_roles_revoked','family_departure_review')
                AND json_extract(effect.facts_json, '$.reason_code')=m.result
            LEFT JOIN event_timeline roster ON roster.guild_id=CAST(r.guild_id AS TEXT) AND roster.source='discord'
                AND roster.source_id=(
                    SELECT receipt.source_id FROM event_timeline receipt
                    WHERE receipt.guild_id=CAST(r.guild_id AS TEXT) AND receipt.source='discord'
                      AND receipt.source_id IN (
                          :roster_prefix || r.review_id || ':' || r.revision || ':applied',
                          :roster_prefix || r.review_id || ':' || r.revision || ':already_clear',
                          :roster_prefix || r.review_id || ':' || r.revision || ':partial'
                      )
                      AND receipt.reference_id=CAST(r.review_id AS TEXT) AND receipt.subject_user_id=CAST(r.user_id AS TEXT)
                      AND receipt.kind='family_roles_revoked' AND json_extract(receipt.facts_json, '$.operation')='majestic_departure'
                      AND receipt.source_id=:roster_prefix || r.review_id || ':' || r.revision || ':' ||
                          json_extract(receipt.facts_json, '$.reason_code')
                    ORDER BY (json_extract(receipt.facts_json, '$.reason_code')='partial'),
                             receipt.occurred_at DESC, receipt.source_id LIMIT 1
                )
            WHERE r.guild_id=:guild_id AND r.review_id IN (SELECT value FROM json_each(:review_ids))
            """, parameters,
        )
        history = await db.fetchall(
            """
            SELECT r.review_id, r.revision, decision.occurred_at,
                   json_extract(decision.facts_json, '$.reason_code') AS reason,
                   json_extract(decision.facts_json, '$.decision_surface') AS surface
            FROM majestic_departure_reviews r
            JOIN event_timeline decision ON decision.guild_id=CAST(r.guild_id AS TEXT)
                AND decision.subject_user_id=CAST(r.user_id AS TEXT) AND decision.reference_id=CAST(r.review_id AS TEXT)
                AND decision.source='discord' AND decision.kind='family_departure_review'
                AND decision.source_id LIKE 'majestic-departure-review:' || r.review_id || ':%'
            WHERE r.guild_id=:guild_id AND r.review_id IN (SELECT value FROM json_each(:review_ids))
            ORDER BY decision.occurred_at, decision.source_id
            """, parameters,
        )
    except OperationalError:
        # The card and successful decision receipts can still be displayed while enrichment is unavailable.
        details, history = (), ()
    lookup = {(row["review_id"], row["revision"]): dict(row) for row in details}
    decisions = defaultdict(list)
    for row in history:
        status = {"review_warn_confirmed": "warn", "review_departure_confirmed": "departure"}.get(row["reason"])
        at = _timestamp(row["occurred_at"])
        if status is not None and at is not None:
            decisions[(row["review_id"], row["revision"])].append({"status": status, "at": at, "surface": row["surface"]})
    return [_payload(review, lookup.get((review.review_id, review.revision), {}),
                     decisions[(review.review_id, review.revision)]) for review in reviews]


async def reviews(request: web.Request) -> web.Response:
    guild_id, _, store = await _access(request)
    scope = request.query.get("scope", "open")
    if scope not in {"open", "closed"}:
        raise web.HTTPBadRequest(text="Выберите открытые или закрытые проверки.")
    before_raw = request.query.get("before")
    before = _id(before_raw) if before_raw is not None else None
    page = await store.page(guild_id, open_only=scope == "open", before=before, limit=_PAGE_SIZE + 1)
    return _reply({"reviews": await _payloads(request, page[:_PAGE_SIZE]), "has_more": len(page) > _PAGE_SIZE})


async def _case(request: web.Request, guild_id: int, store: DepartureReviewStore) -> DepartureReview:
    review = await store.get(guild_id, _id(request.match_info["review_id"]))
    if review is None:
        raise web.HTTPNotFound(text="Проверка выхода не найдена.")
    return review


async def load_departure_roster(context: core.WebContext) -> tuple[int | None, set[str] | None]:
    path = context.settings.majestic_family_snapshot_path
    if path is None:
        return None, None
    snapshot = await asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME))
    observed_at = _timestamp(snapshot["observed_at"])
    if snapshot["status"] != "ready":
        return observed_at, None
    return observed_at, {member["static_id"] for member in snapshot["members"]}


async def departure_role_context(
    context: core.WebContext, review: DepartureReview, roster: tuple[int | None, set[str] | None], *,
    checked_at: float, connection=None,
) -> dict:
    observed_at, present = roster
    if present is None or observed_at is None or not review.updated_at < observed_at <= checked_at:
        return {"roster_observed_at": observed_at, "reason": "awaiting_roster"}
    identities = getattr(context.application_service, "identities", None)
    if identities is not None:
        try:
            transaction = context.database.read_transaction() if connection is None else nullcontext(connection)
            async with transaction as current:
                row = await (await current.execute(
                    """
                    SELECT binding_key FROM majestic_departure_reviews
                    WHERE guild_id=? AND review_id=? AND revision=?
                    """, (review.guild_id, review.review_id, review.revision),
                )).fetchone()
                if row is not None:
                    characters = await list_roster_characters(
                        identities, review.guild_id, review.user_id, connection=current,
                    )
                    if binding_key(characters) == row["binding_key"] and any(
                        character.static_id != review.static_id and character.static_id in present
                        for character in characters
                    ):
                        return {"roster_observed_at": observed_at, "reason": "another_character_present"}
        except OperationalError:
            # Keep the saved review visible when its supplemental evidence is temporarily unavailable.
            pass
    return {"roster_observed_at": observed_at, "reason": None}


async def _detail_payload(request: web.Request, review: DepartureReview) -> dict:
    payload = (await _payloads(request, [review]))[0]
    context = core._ctx(request)
    if accounting := await departure_accounting_details(context.database, review.review_id):
        payload["accounting"] = accounting
    if review.status == "departure":
        roster = await load_departure_roster(context)
        payload["role_context"] = await departure_role_context(
            context, review, roster, checked_at=datetime.now(UTC).timestamp(),
        )
    return payload


async def detail(request: web.Request) -> web.Response:
    guild_id, _, store = await _access(request)
    review = await _case(request, guild_id, store)
    return _reply({"review": await _detail_payload(request, review)})


async def decide(request: web.Request) -> web.Response:
    await core._require_csrf(request)
    payload = await core._read_json(request)
    decision, revision = payload.get("decision"), payload.get("revision")
    if (payload.keys() != {"decision", "revision", "confirmed"} or payload["confirmed"] is not True
            or decision not in ("warn", "departure") or type(revision) is not int or not 0 < revision <= _MAX_ID):
        raise web.HTTPBadRequest(text="Подтвердите решение для текущей версии карточки.")
    guild_id, actor, store = await _access(request, write=True)
    review = await _case(request, guild_id, store)
    if actor == review.user_id:
        raise web.HTTPForbidden(text="Попросите другого руководителя принять решение по вашей карточке.")
    updated = await store.resolve(
        guild_id, review.review_id, expected_revision=revision, actor_id=actor,
        decision=decision, now=datetime.now(UTC), surface="web",
    )
    if updated is None:
        raise web.HTTPConflict(text="Карточка обновилась. Проверьте текущий статус.")
    return _reply({"review": await _detail_payload(request, updated)})


def add_routes(router: web.UrlDispatcher) -> None:
    router.add_get(DEPARTURE_REVIEW_API_PATH, reviews, allow_head=False)
    router.add_get(DEPARTURE_REVIEW_API_PATH + "/{review_id}", detail, allow_head=False)
    router.add_post(DEPARTURE_REVIEW_API_PATH + "/{review_id}/decision", decide)
