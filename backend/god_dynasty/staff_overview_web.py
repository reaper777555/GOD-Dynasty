"""Small, permission-scoped queues for the staff landing page."""

import asyncio
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, urlencode

from aiohttp import web

from . import web as core
from .applications import ACTIVE_STATUSES
from .config import DEFAULT_GUILD_ID
from .discord_access import DiscordUnavailable, can_decide_application, can_review_family_departure, can_review_restricted_return
from .gathering_announcement_review import RECEIPT as ANNOUNCEMENT_REVIEW_RECEIPT, REVIEWABLE as ANNOUNCEMENT_REVIEWABLE
from .gatherings import GATHERING_ANNOUNCEMENT_TOPIC, Gatherings
from .majestic_departure_review import ROSTER_ROLE_RECEIPT_PREFIX, _review
from .majestic_departure_review_web import departure_role_context, load_departure_roster
from .majestic_family import SNAPSHOT_STALE_AFTER, read_current_snapshot
from .majestic_family_members import MEMBERS_FILE_NAME, read_current_members
from .majestic_recovery_web import PAGE as MAJESTIC_RECOVERY_PAGE, _watchdog_state
from .majestic_roster_links import can_link_roster_member
from .majestic_watchdog import _recovery_status
from .member_return import joined_key, same_discord_visit
from .outbox import (
    APPLICATION_APPROVER_DENIAL_RECEIPTS, APPLICATION_APPROVER_DENIAL_SQL,
    APPLICATION_TICKET_RETRY_BLOCKERS, APPLICATION_TICKET_RETRY_SQL, GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC,
)
from .recruitment_cases import RecruitmentCases
from .return_queue_web import return_queue


_VISIBLE_ITEMS = 5
_DELIVERY_GRACE = 120
_REPORT_GRACE = 300
_RETURN_ROLE_LABELS = {
    "rejected": "Повторная заявка отклонена",
    "check_refused": "Повторная заявка закрыта после отказа от проверки",
    "withdrawn": "Повторная заявка закрыта",
}
_DEPARTURE_REASONS = {
    "admin_removed": "Majestic отметил исключение администратором игры",
    "left": "В журнале Majestic появился выход из семьи",
    "family_removed": "В журнале Majestic появилось увольнение из семьи",
    "journal_removed": "В журнале Majestic появилось увольнение из семьи",
    "roster_missing": "Участник пропал из подтверждённого состава Majestic",
}


def _delivery_progress(row) -> dict:
    state = row["delivery_state"]
    return {
        "retry_at": row["retry_at"] if state in {"pending", "retry_scheduled"} else None,
        "next_step": {
            "processing": "Бот выполняет попытку",
            "dead": "Откройте карточку и проверьте доставку",
            "sent": "Проверьте карточку для подтверждения",
        }.get(state),
    }


def _application_queue_progress(row) -> dict:
    if row["role_review_required_at"]:
        return {"note": "Требуется сверка выдачи роли", "next_step": "Проверьте выдачу роли в карточке"}
    if row["role_approver_recheck_required"]:
        return {
            "note": "У сотрудника, одобрившего заявку, больше нет права принимать заявки",
            "next_step": "Рекрутеру или руководителю с нужными правами нужно нажать «Принять» в карточке заявки в Discord",
            "retry_at": None,
        }
    if row["status"] == "accepted_pending_role":
        return {"note": "Выдача FQ пока не подтверждена", **_delivery_progress(row)}
    return {"note": None}


async def _application_queue(connection, guild_id: int, *, status: str) -> dict:
    rows = await (await connection.execute(
        f"""
        WITH queue AS (
            SELECT a.application_id, a.applicant_user_id, a.reviewer_user_id, a.status,
                   CASE WHEN a.status = 'accepted_pending_role' THEN COALESCE(
                     (SELECT MAX(event.created_at) FROM application_events event
                      WHERE event.application_id = a.application_id
                        AND event.event_type = 'status_changed' AND event.to_status = a.status),
                     a.updated_at
                   ) ELSE a.submitted_at END AS wait_started_at,
                   a.version
            FROM applications a
            WHERE a.status = ? AND a.closed_at IS NULL AND a.redacted_at IS NULL
              AND (a.status != 'new' OR a.reviewer_user_id IS NULL)
        )
        SELECT a.*, unixepoch(a.wait_started_at) AS wait_since,
               applicant.display_name AS applicant_name, reviewer.display_name AS reviewer_name,
               reservation.role_review_required_at, delivery.status AS delivery_state,
               CASE WHEN a.status='accepted_pending_role' AND reservation.application_id IS NOT NULL
                    THEN {APPLICATION_APPROVER_DENIAL_SQL} ELSE 0 END AS role_approver_recheck_required,
               unixepoch(delivery.next_attempt_at) AS retry_at, COUNT(*) OVER () AS total
        FROM queue a
        LEFT JOIN member_profiles applicant ON applicant.user_id = CAST(a.applicant_user_id AS TEXT)
        LEFT JOIN member_profiles reviewer ON reviewer.user_id = CAST(a.reviewer_user_id AS TEXT)
        LEFT JOIN application_static_reservations reservation
            ON reservation.application_id = a.application_id AND reservation.guild_id = ?
            AND reservation.application_version = a.version AND reservation.user_id = a.applicant_user_id
        LEFT JOIN outbox delivery ON a.status = 'accepted_pending_role'
            AND delivery.dedupe_key = 'application:' || a.application_id || ':v' || a.version
            AND delivery.topic = 'application.status_changed' AND delivery.aggregate_type = 'application'
        ORDER BY wait_since IS NULL, wait_since, a.application_id
        LIMIT ?
        """, (status, *APPLICATION_APPROVER_DENIAL_RECEIPTS, guild_id, _VISIBLE_ITEMS),
    )).fetchall()
    return {
        "id": "unassigned_applications" if status == "new" else "pending_roles",
        "total": rows[0]["total"] if rows else 0,
        "items": [{
            "id": row["application_id"],
            "title": row["applicant_name"] or f"Заявка · Discord {row['applicant_user_id']}",
            "assignee": (row["reviewer_name"] or "Рекрутер") if row["reviewer_user_id"] else None,
            "wait_since": row["wait_since"],
            "href": "/staff/applications?" + urlencode({"application": row["application_id"]}),
            **_application_queue_progress(row),
        } for row in rows],
    }


async def _application_cards(connection, guild_id: int, now: int) -> tuple[list[dict], int]:
    rows = await (await connection.execute(
        f"""
        SELECT a.application_id, a.reviewer_user_id, applicant.display_name AS applicant_name,
               reviewer.display_name AS reviewer_name, unixepoch(a.submitted_at) AS wait_since,
               CASE WHEN ({APPLICATION_TICKET_RETRY_SQL}) THEN 'retry_scheduled' ELSE o.status END AS delivery_state,
               unixepoch(o.next_attempt_at) AS retry_at, COUNT(*) OVER () AS total
        FROM applications a
        JOIN outbox o ON o.dedupe_key='application:' || a.application_id || ':submitted'
            AND o.topic='application.submitted' AND o.aggregate_type='application'
            AND o.aggregate_id=a.application_id
        LEFT JOIN application_discord_submissions ds ON ds.application_id=a.application_id
        LEFT JOIN member_profiles applicant ON applicant.user_id=CAST(a.applicant_user_id AS TEXT)
        LEFT JOIN member_profiles reviewer ON reviewer.user_id=CAST(a.reviewer_user_id AS TEXT)
        WHERE a.status IN ({','.join('?' for _ in ACTIVE_STATUSES)}) AND a.closed_at IS NULL AND a.redacted_at IS NULL
          AND (ds.guild_id IS NULL OR ds.guild_id=?) AND unixepoch(a.submitted_at)<=?
          AND (o.status<>'pending' OR o.attempts>0 OR unixepoch(o.next_attempt_at)<=?)
          AND NOT EXISTS (SELECT 1 FROM application_ticket_receipts receipt WHERE receipt.application_id=a.application_id)
        ORDER BY wait_since, a.application_id LIMIT ?
        """, (*APPLICATION_TICKET_RETRY_BLOCKERS, *sorted(ACTIVE_STATUSES), guild_id,
              now - _DELIVERY_GRACE, now, _VISIBLE_ITEMS),
    )).fetchall()
    return [{
        "id": row["application_id"],
        "title": row["applicant_name"] or "Заявка в семью",
        "assignee": (row["reviewer_name"] or "Рекрутер") if row["reviewer_user_id"] else None,
        "wait_since": row["wait_since"],
        "href": "/staff/applications?" + urlencode({"application": row["application_id"]}),
        "note": "Создание карточки в Discord не подтверждено",
        **_delivery_progress(row),
    } for row in rows], rows[0]["total"] if rows else 0


async def _role_removals(
    context, connection, now: int, roster: tuple[int | None, set[str] | None],
) -> tuple[list[dict], int]:
    settings = context.settings
    rows = await (await connection.execute(
        """
        SELECT r.*, journal.result,
               partial.occurred_at AS partial_at, COUNT(*) OVER () AS total
        FROM majestic_departure_reviews r
        LEFT JOIN god_departure_balance_jobs job ON job.review_id=r.review_id AND job.revision=r.revision
        LEFT JOIN majestic_membership_events journal ON journal.guild_id=r.guild_id AND journal.source_ordinal=r.source_ordinal
            AND journal.user_id=r.user_id AND journal.static_id=r.static_id
        LEFT JOIN event_timeline partial ON partial.guild_id=CAST(r.guild_id AS TEXT) AND partial.source='discord'
            AND partial.source_id=:receipt_prefix || r.review_id || ':' || r.revision || ':partial'
            AND partial.kind='family_roles_revoked' AND partial.subject_user_id=CAST(r.user_id AS TEXT)
        WHERE r.guild_id=:guild_id AND r.status='departure' AND r.resolved_by IS NOT NULL AND r.binding_key<>'[]'
          AND r.updated_at<=:cutoff
          AND (job.review_id IS NOT NULL OR journal.result IN ('discord_hierarchy','partial') OR partial.source_id IS NOT NULL)
          AND NOT EXISTS (SELECT 1 FROM majestic_departure_reviews newer WHERE newer.guild_id=r.guild_id
              AND newer.user_id=r.user_id AND newer.review_id>r.review_id)
          AND NOT EXISTS (SELECT 1 FROM god_departure_balance_resets settled WHERE settled.review_id=r.review_id)
          AND NOT EXISTS (SELECT 1 FROM event_timeline receipt
              WHERE receipt.guild_id=CAST(r.guild_id AS TEXT) AND receipt.source='discord'
                AND receipt.kind='family_roles_revoked' AND receipt.subject_user_id=CAST(r.user_id AS TEXT)
                AND receipt.source_id IN (
                    :receipt_prefix || r.review_id || ':' || r.revision || ':applied',
                    :receipt_prefix || r.review_id || ':' || r.revision || ':already_clear'
                ))
        ORDER BY r.updated_at, r.review_id LIMIT :limit
        """, {"guild_id": settings.guild_id, "cutoff": now - _DELIVERY_GRACE, "receipt_prefix": ROSTER_ROLE_RECEIPT_PREFIX,
              "limit": _VISIBLE_ITEMS},
    )).fetchall()
    items = []
    for row in rows:
        if row["result"] == "discord_hierarchy" or row["partial_at"] or row["result"] == "partial":
            note = ("Discord ограничил снятие ролей" if row["result"] == "discord_hierarchy" else
                    "Часть семейных ролей осталась")
            next_step = "Проверьте права бота и положение ролей в Discord"
        else:
            review = _review(row)
            assert review is not None
            role_context = await departure_role_context(context, review, roster, checked_at=now, connection=connection)
            reason = role_context["reason"]
            if reason == "another_character_present":
                note = "В семье остался другой подтверждённый персонаж"
                next_step = "Семейные роли сохраняются. Действий не требуется"
            else:
                note = ("Свежий состав Majestic ещё не подтверждён" if reason == "awaiting_roster" else
                        "Снятие семейных ролей не подтверждено")
                next_step = ("Бот продолжит автоматическую сверку ролей" if settings.majestic_roster_roles_mode == "active" else
                             "Передайте проверку администратору бота")
        items.append({
            "id": str(row["review_id"]),
            "title": row["display_name"] or "Участник GOD",
            "assignee": "Руководство",
            "wait_since": row["updated_at"],
            "href": f"/staff/departure-reviews/{row['review_id']}",
            "note": note,
            "next_step": next_step,
        })
    return items, rows[0]["total"] if rows else 0


async def _blocked_nicknames(connection, guild_id: int) -> tuple[list[dict], int]:
    rows = await (await connection.execute(
        """
        SELECT i.user_id, i.display_name, i.changed_at, i.next_attempt, COUNT(*) OVER () AS total
        FROM member_identities i
        JOIN family_member_observations member ON member.user_id=i.user_id AND member.has_family_role=1
        WHERE i.guild_id=? AND i.proof<>'submitted' AND i.nickname_sync_result='blocked'
        ORDER BY i.changed_at, i.user_id LIMIT ?
        """, (guild_id, _VISIBLE_ITEMS),
    )).fetchall()
    return [{
        "id": str(row["user_id"]),
        "title": row["display_name"] or "Участник GOD",
        "assignee": "Руководство",
        "wait_since": row["changed_at"],
        "href": f"https://discord.com/users/{row['user_id']}",
        "note": "Discord не разрешил изменить ник",
        "retry_at": row["next_attempt"] or None,
        "next_step": "Проверьте права бота и положение ролей в Discord",
    } for row in rows], rows[0]["total"] if rows else 0


async def _capture_publications(connection, guild_id: int, now: int) -> tuple[list[dict], int]:
    rows = await (await connection.execute(
        f"""
        SELECT g.id, g.title, g.status AS gathering_status, p.discord_message_id, o.status AS delivery_state,
               CASE WHEN {ANNOUNCEMENT_REVIEWABLE} THEN p.revision END AS review_revision,
               o.status='dead' AND instr(o.last_error,'gathering announcement was removed from Discord')>0 AS message_removed,
               (o.last_error='GatheringResultLinkPending' OR
                instr(o.last_error,'capture result destination needs verification')>0) AS result_link_pending,
               unixepoch(o.next_attempt_at) AS retry_at,
               unixepoch(COALESCE(o.created_at,g.saved_at,g.created_at)) AS wait_since,
               COUNT(*) OVER () AS total
        FROM family_gatherings g
        JOIN family_gathering_publications p ON p.gathering_id=g.id
        LEFT JOIN outbox o ON o.dedupe_key='gathering:' || g.id || ':announcement:' || p.revision
            AND o.topic IN (?, ?) AND o.aggregate_type='gathering' AND o.aggregate_id=g.id
        WHERE g.guild_id=? AND (g.status='active' OR p.discord_message_id IS NOT NULL)
          AND (p.discord_message_id IS NULL OR p.delivered_revision<p.revision)
          AND NOT (COALESCE(({ANNOUNCEMENT_REVIEWABLE}),0) AND {ANNOUNCEMENT_REVIEW_RECEIPT})
          AND unixepoch(COALESCE(o.created_at,g.saved_at,g.created_at))<=?
          AND (o.status IS NULL OR o.status<>'pending' OR o.attempts>0 OR unixepoch(o.next_attempt_at)<=?)
        ORDER BY wait_since, g.id LIMIT ?
        """, (GATHERING_ANNOUNCEMENT_TOPIC, GATHERING_CAPTURE_ANNOUNCEMENT_TOPIC,
              guild_id, now - _DELIVERY_GRACE, now, _VISIBLE_ITEMS),
    )).fetchall()
    return [{
        "id": row["id"],
        "title": row["title"],
        "assignee": "Организатор сбора",
        "wait_since": row["wait_since"],
        "href": "/staff/gatherings/" + quote(row["id"], safe=""),
        "note": ("Исходная карточка удалена из Discord" if row["message_removed"] else
                 "Ссылка на итог ждёт проверки канала Discord" if row["result_link_pending"] else
                 "Закрытие карточки в Discord не подтверждено" if row["gathering_status"] == "saved" else
                 "Обновление анонса в Discord не подтверждено" if row["discord_message_id"] else
                 "Публикация анонса в Discord не подтверждена"),
        **_delivery_progress(row),
        **({"review_revision": row["review_revision"]} if row["review_revision"] is not None else {}),
    } for row in rows], rows[0]["total"] if rows else 0


async def _automatic_report(context, now: datetime) -> tuple[list[dict], int]:
    today = now.astimezone(context.family_reports.timezone).date()
    items = []
    for day in (today - timedelta(days=1), today):
        delivery = await core._scheduled_family_report_delivery(context, day, now)
        if not delivery or delivery["status"] == "sent" or not delivery.get("scheduled_at"):
            continue
        queued = delivery["status"] == "queued"
        if day != today and not queued:
            continue
        scheduled = int(datetime.fromisoformat(delivery["scheduled_at"]).timestamp())
        if now.timestamp() < scheduled + _REPORT_GRACE:
            continue
        items.append({
            "id": delivery["day"],
            "title": "Ежедневная сводка",
            "assignee": "Руководство",
            "wait_since": scheduled,
            "href": "/staff/reports?" + urlencode({"period": "yesterday", "dispatch": day.isoformat()}),
            "note": f"Получили в Discord {delivery['sent']} из {delivery['total']}",
            "next_step": ("Бот повторяет отправку тем, по кому ещё нет результата. Проверка раз в минуту"
                          if queued else "Проверьте доступность личных сообщений"),
        })
    return items, len(items)


async def _capture_result_reviews(context, connection, now: datetime) -> tuple[list[dict], int]:
    gatherings = Gatherings(context.database, context.settings.guild_id)
    reviews = await gatherings.capture_result_reviews(connection, now)
    return [{
        "id": review["id"],
        "title": review["title"],
        "assignee": "Организатор сбора",
        "wait_since": review["ready_at"],
        "href": "/staff/gatherings/" + quote(review["id"], safe=""),
        "note": ("Есть подтверждённый итог для сверки" if review["candidate_count"] == 1 else
                 "Есть несколько подтверждённых итогов для сверки"),
        "next_step": ("Сверьте время матча и привяжите итог, чтобы завершить сбор" if review["status"] == "active"
                      else "Сверьте время матча и привяжите итог к архивной карточке"),
    } for review in reviews[:_VISIBLE_ITEMS]], len(reviews)


def _source_issue(kind: str, title: str, observed: str | None, *, impact: str, next_step: str,
                  href: str, wait_since: int | None = None, assignee: str = "Сборщик Majestic") -> dict:
    return {
        "id": kind, "title": title, "assignee": assignee, "wait_since": wait_since,
        "observed_at": int(datetime.fromisoformat(observed).timestamp()) if observed else None,
        "note": impact, "next_step": next_step, "href": href,
    }


async def _majestic_source_issues(context, actor: int, roles: frozenset[int], *, leadership: bool,
                                  now: datetime) -> list[dict]:
    settings = context.settings
    roster_access = can_link_roster_member(settings, actor, roles)
    if not (leadership or roster_access) or settings.shadow_mode:
        return []

    items = []
    path = settings.majestic_family_snapshot_path
    if path:
        family, members = await asyncio.gather(
            asyncio.to_thread(read_current_snapshot, path),
            asyncio.to_thread(read_current_members, path.with_name(MEMBERS_FILE_NAME)),
        )
        if members["status"] != "ready":
            items.append(_source_issue(
                "roster", "Состав Majestic задерживается", members.get("observed_at"), href="/staff/roster",
                impact="Привязки и автоматическая сверка ролей ждут свежего состава.",
                next_step="Сборщик повторяет выгрузку. После обновления можно продолжить привязки.",
            ))

        sections = family.get("sections", {})
        journal = await context.database.fetchone(
            "SELECT status, checkpoint_observed_at FROM majestic_journal_checkpoints WHERE section = 'journal'",
        )
        live_journal = sections.get("journal", {}).get("observed_at")
        checkpoint = journal["checkpoint_observed_at"] if journal else None
        journal_ready = (family["status"] == "ready" and checkpoint and journal["status"] != "gap"
                         and now - datetime.fromisoformat(checkpoint) <= SNAPSHOT_STALE_AFTER)
        watch = await asyncio.to_thread(_watchdog_state) if settings.majestic_recovery_status_path else None
        incident = watch.incident if watch else None
        if (incident and not incident.recovered_at and (incident.login_required or incident.console_offered)
                and family["status"] != "ready"):
            can_recover = (settings.guild_id == DEFAULT_GUILD_ID and settings.majestic_recovery_owner_id == actor
                           and bool(roles & settings.staff_role_ids) and settings.public_base_url.startswith("https://"))
            items.insert(0, _source_issue(
                "source_access", "Majestic запрашивает вход" if incident.login_required else "Нужно проверить Majestic",
                family.get("observed_at"), href=MAJESTIC_RECOVERY_PAGE if can_recover else "/staff/roster",
                impact="Автоматическая загрузка журнала и финансов задерживается.",
                next_step=("Откройте консоль Majestic ID и проверьте сеанс." if can_recover else
                           "Нужен владелец, у которого есть доступ к консоли Majestic ID."),
                wait_since=incident.first_failure, assignee="Владелец GOD",
            ))

        anchor = watch.last_outage_after if watch else 0
        backfill = await asyncio.to_thread(
            _recovery_status, settings.majestic_recovery_status_path, anchor, int(now.timestamp()),
        ) if anchor else None
        if not journal_ready or backfill in {"in_progress", "limited"}:
            impact = "Выходы и сводка движений ждут сверки журнала."
            if members["status"] == "ready":
                impact = "Состав свежий. Привязки доступны. " + impact
            items.append(_source_issue(
                "journal", ("Пропуск в журнале Majestic" if backfill == "limited" else
                            "Журнал Majestic сверяется" if journal_ready else "Журнал Majestic задерживается"),
                checkpoint or live_journal, href="/staff/majestic-family" if leadership else "/staff/roster",
                impact=impact, next_step=("Сверка за время сбоя неполная. Руководителю стоит проверить пропуск в журнале."
                                          if backfill == "limited" else "Сборщик продолжает сверку автоматически."),
                assignee="Руководство" if backfill == "limited" else "Сборщик Majestic",
            ))
        if leadership and family["status"] != "ready":
            items.append(_source_issue(
                "financial", "Финансы Majestic обновляются с задержкой", sections.get("money", {}).get("observed_at"),
                href="/staff/majestic-family", impact="Банк показывает последние подтверждённые данные.",
                next_step="Сборщик повторяет загрузку автоматически.",
            ))

    if leadership and settings.majestic_captures_api_key:
        captures = context.majestic_captures.feed_health()
        if captures["status"] != "ready":
            items.append(_source_issue(
                "capture_results", "Итоги каптов Majestic задерживаются", captures["observed_at"],
                href="/staff/gatherings", impact="Закрытие каптов по итогам ждёт подтверждения из архива.",
                next_step="Обновление итогов повторяется автоматически.",
            ))
    return items


def _departure_progress(row, actor: int, *, shadow_mode: bool) -> dict:
    warned = row["status"] == "warn"
    note = "Варн подтверждён" if warned else _DEPARTURE_REASONS.get(row["source"], "Обнаружено изменение в составе Majestic")
    if row["user_id"] == actor:
        next_step = "Решение по вашей карточке принимает другой руководитель"
    elif shadow_mode:
        next_step = "В безопасном режиме решение временно недоступно"
    elif warned:
        next_step = "Семейные роли сохраняются. При возврате проверка закроется автоматически"
    else:
        next_step = "Проверьте причину и отметьте варн или подтвердите выход"
    return {"note": note, "next_step": next_step}


async def _departure_queue(connection, guild_id: int, actor: int, *, shadow_mode: bool) -> dict:
    rows = await (await connection.execute(
        """
        SELECT r.review_id, r.user_id, r.source, r.status, r.opened_at, r.display_name, r.static_id,
               member.display_name AS member_name, COUNT(*) OVER () AS total
        FROM majestic_departure_reviews r
        LEFT JOIN member_profiles member ON member.user_id = CAST(r.user_id AS TEXT)
        WHERE r.guild_id = ? AND r.status IN ('pending', 'warn')
        ORDER BY r.opened_at, r.review_id
        LIMIT ?
        """, (guild_id, _VISIBLE_ITEMS),
    )).fetchall()
    return {
        "id": "departure_reviews",
        "total": rows[0]["total"] if rows else 0,
        "items": [{
            "id": str(row["review_id"]),
            "title": row["display_name"] or row["member_name"] or (
                f"Персонаж #{row['static_id']}" if row["static_id"] else "Участник GOD"
            ),
            "assignee": "Руководство",
            "wait_since": row["opened_at"],
            "href": f"/staff/departure-reviews/{row['review_id']}",
            **_departure_progress(row, actor, shadow_mode=shadow_mode),
        } for row in rows],
    }


async def _terminal_return_cases(database, guild_id: int):
    active_statuses = tuple(sorted(ACTIVE_STATUSES))
    return await database.fetchall(
        f"""
        SELECT c.case_id, c.user_id, c.current_joined_at, a.application_id,
               CASE WHEN a.status = 'withdrawn' AND a.resolution = 'check_refused'
                    THEN 'check_refused' ELSE a.status END AS status,
               coalesce(unixepoch(a.updated_at), c.returned_at) AS wait_since
        FROM member_return_cases c
        JOIN applications a ON a.application_id = (
            SELECT l.application_id FROM member_return_applications l
            WHERE l.case_id = c.case_id AND l.joined_at = c.current_joined_at
            ORDER BY l.created_at DESC, l.rowid DESC LIMIT 1
        ) AND a.applicant_user_id = c.user_id
        WHERE c.guild_id = ? AND c.closed_at IS NULL AND a.redacted_at IS NULL
          AND NOT EXISTS (SELECT 1 FROM member_return_queue_receipts r WHERE r.case_id=c.case_id
                          AND r.visit=c.current_joined_at AND r.exit_at=c.exit_at AND r.outcome IS NOT NULL)
          AND a.status IN ('rejected', 'withdrawn')
          AND NOT EXISTS (
              SELECT 1 FROM applications newer
              WHERE newer.applicant_user_id = c.user_id AND newer.redacted_at IS NULL
                AND (newer.status IN ({','.join('?' for _ in active_statuses)}) OR (
                    newer.status = 'accepted' AND (newer.submitted_at, newer.rowid) > (a.submitted_at, a.rowid)
                ))
          )
        ORDER BY wait_since, c.case_id
        """, (guild_id, *active_statuses),
    )


async def _return_role_conflicts(context, actor: int) -> tuple[list[dict], int]:
    database, settings = context.database, context.settings
    if not await _terminal_return_cases(database, settings.guild_id):
        return [], 0
    try:
        async with asyncio.timeout(3):
            members = await context.discord.roster_members()
    except (DiscordUnavailable, TimeoutError):
        return [{
            "id": "discord-unverified", "title": "Проверка роли FQ", "assignee": "Руководство",
            "wait_since": None, "href": "/staff/applications", "note": "Discord пока не подтвердил роли",
            "next_step": "Проверка повторится автоматически",
        }], 1

    viewer = members.get(str(actor))
    if not can_review_restricted_return(settings, actor, viewer.roles if viewer is not None else frozenset()):
        return [], 0
    observed_at = int(datetime.now(UTC).timestamp())
    items = []
    # A decision or a new Discord visit may have superseded a case while the roster was loading.
    for row in await _terminal_return_cases(database, settings.guild_id):
        member = members.get(str(row["user_id"]))
        if (member is None or member.bot or member.pending or settings.member_role_id not in member.roles
                or not same_discord_visit(joined_key(member.joined_at), row["current_joined_at"])):
            continue
        items.append({
            "id": f"return:{row['case_id']}", "title": f"Сверка FQ · Возвращение №{row['case_id']}",
            "assignee": "Руководство",
            "wait_since": row["wait_since"], "href": "/staff/applications?" + urlencode({"application": row["application_id"]}),
            "note": f"{_RETURN_ROLE_LABELS[row['status']]}. В Discord есть FQ",
            "observed_at": observed_at, "next_step": "Откройте заявку и сверьте выданную роль с решением",
        })
    return items[:_VISIBLE_ITEMS], len(items)


async def staff_overview(request: web.Request) -> web.Response:
    session, roles = await core._require_staff(request)
    context = core._ctx(request)
    settings = context.settings
    actor = int(session.user_id)
    leadership = can_review_family_departure(settings, actor, roles)
    review_returns = can_review_restricted_return(settings, actor, roles)
    roster = await load_departure_roster(context) if leadership and not settings.shadow_mode else (None, None)
    now = datetime.now(UTC)
    as_of = int(now.timestamp())
    delivery_queues = []
    return_checks = None
    async with context.database.read_transaction() as connection:
        queues = [await _application_queue(connection, settings.guild_id, status="new")]
        from .family_leave import review_queue
        from .family_leave_web import can_review

        if can_review(settings, actor, roles):
            delivery_queues.append(("leave_requests", await review_queue(
                connection, settings.guild_id, actor, as_of, _VISIBLE_ITEMS,
            )))
        if can_decide_application(settings, actor, roles):
            queues.append(await _application_queue(connection, settings.guild_id, status="accepted_pending_role"))
            if not settings.shadow_mode:
                delivery_queues.append(("application_cards", await _application_cards(connection, settings.guild_id, as_of)))
        if review_returns:
            return_checks = await return_queue(connection, settings.guild_id, actor, family_role_id=settings.member_role_id, readonly=settings.shadow_mode)
        if leadership:
            departure_queue = await _departure_queue(
                connection, settings.guild_id, actor, shadow_mode=settings.shadow_mode,
            )
            queues.append(departure_queue)
            if not settings.shadow_mode:
                delivery_queues.extend((
                    ("role_removals", await _role_removals(context, connection, as_of, roster)),
                    ("blocked_nicknames", await _blocked_nicknames(connection, settings.guild_id)),
                    ("capture_publications", await _capture_publications(connection, settings.guild_id, as_of)),
                    ("capture_result_reviews", await _capture_result_reviews(context, connection, now)),
                ))
    if leadership and not settings.shadow_mode:
        conflicts, count = await _return_role_conflicts(context, actor) if review_returns else ([], 0)
        if count:
            await core._require_session_still_active(request, session)
        departure_queue["items"] = (conflicts + departure_queue["items"])[:_VISIBLE_ITEMS]
        departure_queue["total"] += count
        delivery_queues.append(("automatic_report", await _automatic_report(context, now)))
    if settings.guild_id == DEFAULT_GUILD_ID and can_link_roster_member(settings, actor, roles):
        state = await RecruitmentCases(context.database, settings.guild_id).status(actor, now)
        labels = {"unlinked": "Без привязки", "outside_server": "Нет на сервере Discord",
                  "without_role": "Нет роли FQ", "conflict": "Спорная привязка"}
        cases = state["cases"]
        delivery_queues.append(("recruitment_cases", ([{
            "id": f"{item['static_id']}:{item['kind']}",
            "title": f"{item['name']} · #{item['static_id']}",
            "assignee": item["assignee_name"] or ("У вас в работе" if item["mine"] else "Рекрутер" if item["assigned"] else None),
            "wait_since": int(datetime.fromisoformat(item["opened_at"]).timestamp()),
            "href": "/staff/roster?" + urlencode({"static": item["static_id"], "discord": item["kind"]}),
            "note": labels[item["kind"]] if item["verified"] else "Не проверено",
            "next_step": "Откройте карточку персонажа" if item["verified"] else "Ждём повторную сверку",
        } for item in cases[:_VISIBLE_ITEMS]], len(cases))))
    source_issues = await _majestic_source_issues(context, actor, roles, leadership=leadership, now=now)
    if source_issues:
        delivery_queues.append(("majestic_sources", (source_issues, len(source_issues))))
    queues.extend({"id": kind, "items": items, "total": total} for kind, (items, total) in delivery_queues if total)
    response = core._json_response({"ok": True, "as_of": as_of, "queues": queues, "return_checks": return_checks})
    response.headers["Cache-Control"] = "private, no-store"
    return response
