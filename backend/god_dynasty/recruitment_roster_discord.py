"""Render the recruiter-facing GOD roster digest without Discord account details."""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import discord

from .member_identity import normalize_static_id

if TYPE_CHECKING:
    from .recruitment_roster_report import RecruitmentRosterReport, RosterIssue


_MOSCOW = ZoneInfo("Europe/Moscow")
_DISCORD_REFERENCE = re.compile(r"<(?:@!?|@&|#)[0-9]+>")
_INCOMPLETE_JOURNAL = {
    "partial": "Журнал Majestic неполный. Указаны подтверждённые записи.",
    "unavailable": "Журнал Majestic недоступен. Полный итог пока неизвестен.",
}


def _observed_at(stamp: datetime) -> str:
    return stamp.astimezone(_MOSCOW).strftime("%d.%m.%Y %H:%M МСК")


def _issue_label(issue: RosterIssue, roster_url: str | None = None, kind: str | None = None) -> str:
    raw_name = _DISCORD_REFERENCE.sub(" ", issue.name or "")
    visible = "".join(
        " " if character in "<>" or unicodedata.category(character).startswith("C") else character
        for character in raw_name
    )
    name = " ".join(visible.split())[:80] or "Ник неизвестен"
    label = discord.utils.escape_markdown(discord.utils.escape_mentions(name), ignore_links=False)
    static_id = normalize_static_id(issue.static_id)
    if not static_id:
        return f"{label} · Static ID неизвестен"
    text = f"{label} · `#{static_id}`"
    if roster_url is None:
        return text
    target = {"static": static_id, **({"discord": kind} if kind else {})}
    return f"[{text}]({roster_url}?{urlencode(target)})"


def _summary_list(rows: list[str], *, empty: str) -> str:
    if not rows:
        return empty
    preview = rows[:3]
    if len(rows) > len(preview):
        preview.append(f"Ещё {len(rows) - len(preview)} в файле сводки")
    return "\n".join(preview)


def _count(value: int, *, complete: bool) -> str:
    if complete:
        return f"**{value}**"
    return f"подтверждено **{value}**" if value else "неизвестно"


def render_recruitment_roster(
    report: RecruitmentRosterReport, *, report_day: date, roster_url: str, accepted_count: int,
) -> tuple[discord.Embed, str]:
    title = f"Сводка для рекрутеров · {report_day:%d.%m.%Y}"
    roster_link = f"[Открыть состав семьи]({roster_url})"
    overview = discord.Embed(title=title, description=roster_link, colour=discord.Colour.from_rgb(206, 34, 54))
    lines = [f"# {title}", "", roster_link, ""]

    journal_complete = report.journal_status == "complete"
    joined = _count(report.joined_count, complete=journal_complete)
    left = _count(report.left_count, complete=journal_complete)
    movements = [
        f"Вступили в семью в Majestic · {joined}",
        f"Покинули семью в Majestic · {left}",
        f"Одобренные заявки · **{accepted_count}**",
    ]
    if note := _INCOMPLETE_JOURNAL.get(report.journal_status):
        movements.append(note)
    if report.journal_observed_at:
        movements.append(f"Последнее подтверждение журнала · {_observed_at(report.journal_observed_at)}")
    if report.unattributed_count:
        movements.append(f"События с неполной идентификацией · **{report.unattributed_count}**")
    overview.add_field(name="Движение в семье · МСК", value="\n".join(movements), inline=False)
    lines.extend(["## Движение в семье · МСК", "", *movements, ""])

    if report.roster_total is None:
        state = ["Состав Majestic недоступен. Списки привязок пока неизвестны."]
    else:
        prefix = "Состав Majestic" if report.roster_status == "ready" else "Последний сохранённый состав Majestic"
        state = [f"{prefix} · **{report.roster_total}**"]
        if report.roster_observed_at:
            state.append(f"Снимок состава · {_observed_at(report.roster_observed_at)}")
        if report.roster_status != "ready":
            state.append("Ожидаем свежий состав для сверки с Discord.")
        elif not report.discord_checked:
            state.append("Не удалось подтвердить наличие аккаунтов на сервере Discord и роль FQ.")
        else:
            state.append(f"Привязаны и имеют роль FQ · **{report.active_count}**")
            if report.discord_unknown_count:
                state.append(f"Не удалось проверить доступ · **{report.discord_unknown_count}**")
    overview.add_field(name="Текущий состав и Discord", value="\n".join(state), inline=False)
    lines.extend(["## Текущий состав и Discord", "", *state, ""])

    if report.roster_status == "ready":
        cohorts = [("Без привязки Discord", "unlinked", report.unlinked)]
        if report.discord_checked:
            cohorts.extend([("Нет на сервере Discord", "outside_server", report.outside_server),
                            ("На сервере без роли FQ", "without_role", report.without_role)])
        cohorts.append(("Спорные привязки", "conflict", report.conflicts))
        for heading, kind, issues in cohorts:
            label = f"{heading} · {len(issues)}"
            rows = [_issue_label(issue, roster_url, kind) for issue in issues]
            cohort_link = f"[Открыть список]({roster_url}?{urlencode({'discord': kind})})"
            preview = _summary_list(rows, empty="Нет подтверждённых случаев")
            overview.add_field(name=label, value=f"{preview}\n{cohort_link}", inline=False)
            lines.extend([f"### {label}", "", cohort_link, "",
                          *([f"- {row}" for row in rows] or ["Нет подтверждённых случаев."]), ""])

    for heading, issues in (("Вступили в Majestic", report.joined), ("Покинули семью в Majestic", report.left)):
        if issues:
            lines.extend([f"### {heading}", "", *(f"- {_issue_label(issue, roster_url)}" for issue in issues), ""])

    return overview, "\n".join(lines).rstrip() + "\n"
