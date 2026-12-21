"""Leadership inbox for unresolved GOD return checks, independent of applications."""
from datetime import UTC, datetime

from aiohttp import web

from . import web as core
from .discord_access import DiscordUnavailable, access_versions, can_review_restricted_return, record_access_change
from .majestic_roster_link_evidence import RosterLinkConflict, RosterLinkEvidenceUnavailable, require_roster_character
from .return_continuity import technical_change
from .member_return import same_discord_visit

LABELS = {
    "fq_removed": "Ранее снята семейная роль FQ",
    "discord_kick": "Ранее исключён из Discord",
    "discord_ban": "Ранее заблокирован в Discord",
    "majestic_expulsion": "Ранее исключён из семьи в игре",
}
_ROWS = """
SELECT c.case_id, c.guild_id, c.user_id, c.exit_kind, c.exit_at, c.current_joined_at,
       c.returned_at, p.display_name, i.static_id, r.assignee, r.outcome, a.application_id
FROM member_return_cases c
LEFT JOIN applications a ON a.application_id=(
    SELECT l.application_id FROM member_return_applications l
    WHERE l.case_id=c.case_id AND l.joined_at=c.current_joined_at
    ORDER BY l.created_at DESC,l.rowid DESC LIMIT 1
) AND a.applicant_user_id=c.user_id AND a.closed_at IS NULL AND a.redacted_at IS NULL
  AND a.status IN ('new','in_review','needs_info','interview','accepted_pending_role')
LEFT JOIN member_profiles p ON p.user_id=CAST(c.user_id AS TEXT)
LEFT JOIN member_identities i ON i.guild_id=c.guild_id AND i.user_id=c.user_id AND i.proof<>'submitted'
LEFT JOIN member_return_queue_receipts r ON r.case_id=c.case_id AND r.visit=c.current_joined_at AND r.exit_at=c.exit_at
WHERE c.guild_id=? AND c.closed_at IS NULL AND c.requires_leadership=1 AND c.current_joined_at IS NOT NULL
"""


async def return_queue(connection, guild_id, actor, *, family_role_id, readonly=False):
    rows = await (await connection.execute(
        _ROWS + " AND r.outcome IS NULL ORDER BY c.returned_at,c.case_id", (guild_id,),
    )).fetchall()
    eligible = set()
    for row in rows:
        if (not readonly and row["assignee"] == actor and row["user_id"] != actor
                and row["exit_kind"] == "fq_removed" and not row["application_id"]
                and await technical_change(connection, guild_id, row["case_id"], row["current_joined_at"],
                                           row["exit_at"], family_role_id)):
            eligible.add(row["case_id"])
    return {"id": "return_checks", "total": len(rows), "items": [{
        "id": str(row["case_id"]),
        "application_id": row["application_id"],
        "title": f"Проверка возврата №{row['case_id']}",
        "subject": row["display_name"] or "Участник GOD",
        "static": row["static_id"],
        "note": LABELS.get(row["exit_kind"], "Решение руководства о возврате"),
        "assignee": "У вас в работе" if row["assignee"] == actor else "В работе у другого руководителя" if row["assignee"] else None,
        "can_confirm_continuity": row["case_id"] in eligible,
        "can_claim": not readonly and row["user_id"] != actor and row["assignee"] is None,
        "can_close": not readonly and row["user_id"] != actor and row["assignee"] == actor,
        "visit": row["current_joined_at"], "exit_at": row["exit_at"],
    } for row in rows]}


async def _verify_continuity(context, actor, key, check):
    async with context.database.read_transaction() as connection:
        row = await (await connection.execute(check, key)).fetchone()
        if row is None or row["outcome"] is not None or row["assignee"] != actor:
            raise web.HTTPConflict(text="Сначала откройте актуальную проверку и возьмите её в работу.")
        if row["user_id"] == actor:
            raise web.HTTPForbidden(text="Свою проверку должен рассмотреть другой руководитель.")
        evidence = await technical_change(connection, *key, context.settings.member_role_id)
        if not evidence:
            raise web.HTTPConflict(text="Непрерывное членство не подтверждено. Сохранена обычная проверка возврата.")
        versions = await access_versions(context.database, key[0], [str(actor), str(evidence.user_id)],
                                         connection=connection)
    lookup = getattr(context.discord, "active_application_membership", None)
    if not callable(lookup):
        raise web.HTTPServiceUnavailable(text="Проверка роли FQ временно недоступна.")
    try:
        await require_roster_character(context.database, context.settings, evidence.static_id)
        member = await lookup(str(evidence.user_id))
    except RosterLinkConflict as exc:
        raise web.HTTPConflict(text="Состав Majestic не подтверждает членство игрока.") from exc
    except (DiscordUnavailable, RosterLinkEvidenceUnavailable, TimeoutError) as exc:
        raise web.HTTPServiceUnavailable(text="Не удалось сверить Discord и Majestic. Повторите проверку позже.") from exc
    if not member or not same_discord_visit(member[1], key[2]) or context.settings.member_role_id not in member[0]:
        raise web.HTTPConflict(text="Изменился вход в Discord или отсутствует роль FQ. Проверьте заявку.")
    return evidence, versions


async def _confirm_continuity(context, connection, key, actor, verified, now, reason):
    evidence, versions = verified
    guild_id, case_id, visit, exit_at = key
    if (await technical_change(connection, *key, context.settings.member_role_id) != evidence
            or await access_versions(context.database, guild_id, list(versions), connection=connection) != versions):
        raise web.HTTPConflict(text="Данные изменились. Повторите проверку.")
    closed = await connection.execute(
        """UPDATE member_return_cases SET closed_at=? WHERE case_id=? AND guild_id=? AND user_id=?
           AND current_joined_at=? AND exit_at=? AND closed_at IS NULL""",
        (now, case_id, guild_id, evidence.user_id, visit, exit_at),
    )
    if closed.rowcount != 1:
        raise web.HTTPConflict(text="Проверка изменилась. Обновите список.")
    await context.repository.audit(
        actor_user_id=str(actor), action="member_return.confirm_continuity", target_type="member_return_case",
        target_id=str(case_id), event_id=f"technical-fq:{case_id}", connection=connection,
        detail={"source": "leadership_review", "reason": reason, "removed": str(evidence.removal),
                "granted": str(evidence.grant)},
    )
    await record_access_change(context.database, guild_id, evidence.user_id, connection=connection)


async def mutate_return_check(request):
    session, roles = await core._require_staff(request)
    context = core._ctx(request)
    settings = context.settings
    actor = int(session.user_id)
    if not can_review_restricted_return(settings, actor, roles):
        raise web.HTTPForbidden(text="Проверки возврата доступны руководству GOD.")
    await core._require_csrf(request, session)
    if settings.shadow_mode:
        raise web.HTTPConflict(text="Действия недоступны в безопасном режиме.")
    raw_id = request.match_info["case_id"]
    if not raw_id.isascii() or not raw_id.isdecimal() or len(raw_id) > 18:
        raise web.HTTPBadRequest(text="Неверный номер проверки.")
    case_id = int(raw_id)
    data = await core._read_json(request)
    action = data.get("action")
    if action == "restore":
        raise web.HTTPConflict(
            text="Для возврата участник должен лично подать новую заявку в Discord. Рассмотрите её в разделе заявок."
        )
    if action not in ("claim", "keep", "confirm_continuity"):
        raise web.HTTPBadRequest(text="Неверное действие.")
    reason = None if action == "claim" else core._required_bounded_text(data.get("reason"), field="Причина", maximum=500)
    key = (settings.guild_id, case_id, data.get("visit"), data.get("exit_at"))
    if not isinstance(key[2], str) or type(key[3]) is not int:
        raise web.HTTPBadRequest(text="Обновите карточку проверки.")
    check = _ROWS + " AND c.case_id=? AND c.current_joined_at=? AND c.exit_at=?"
    verified = None
    if action == "confirm_continuity":
        verified = await _verify_continuity(context, actor, key, check)
    if not can_review_restricted_return(settings, actor, await core._fresh_roles(request, session)):
        raise web.HTTPForbidden(text="Роль руководителя больше не подтверждена.")
    await core._require_session_still_active(request, session)
    now = int(datetime.now(UTC).timestamp())
    async with context.database.transaction() as connection:
        row = await (await connection.execute(check, key)).fetchone()
        if row is None:
            raise web.HTTPConflict(text="Проверка изменилась. Обновите список.")
        if row["user_id"] == actor:
            raise web.HTTPForbidden(text="Свою проверку должен рассмотреть другой руководитель.")
        if row["outcome"] is not None:
            raise web.HTTPConflict(text="Решение уже записано.")
        if action == "claim":
            if row["assignee"] is not None and row["assignee"] != actor:
                raise web.HTTPConflict(text="Проверку уже взял другой руководитель.")
            await connection.execute(
                "INSERT INTO member_return_queue_receipts(case_id,visit,exit_at,assignee,claimed_at) VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING",
                (case_id, key[2], key[3], actor, now),
            )
        else:
            if row["assignee"] != actor:
                raise web.HTTPConflict(text="Сначала возьмите проверку в работу.")
            outcome = action
            if action == "confirm_continuity":
                await _confirm_continuity(context, connection, key, actor, verified, now, reason)
                # Existing two-value receipt schema. An explicit audit event distinguishes
                # a technical correction from historical role grants. HTTP restore stays blocked.
                outcome = "restore"
                reason = "Техническая смена FQ. " + reason
            receipt = await connection.execute(
                """UPDATE member_return_queue_receipts SET outcome=?,reason=?,resolved_by=?,resolved_at=?
                   WHERE case_id=? AND visit=? AND exit_at=? AND outcome IS NULL""",
                (outcome, reason, actor, now, case_id, key[2], key[3]),
            )
            if receipt.rowcount != 1:
                raise web.HTTPConflict(text="Проверка изменилась. Обновите список.")
    return core._json_response({"ok": True})
