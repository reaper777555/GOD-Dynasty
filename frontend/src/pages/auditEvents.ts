import { applicationStatus, formatNumber } from "../lib";
import type { ApplicationStatus, AuditEvent, AuditEventSource } from "../types";

export const auditSources: Record<AuditEventSource, string> = {
  application: "Заявки",
  interview: "Обзвоны",
  discord: "Discord",
  moderation: "Модерация",
  web: "Веб-панель",
};

const actions: Record<string, string> = {
  application_submitted: "Подана заявка",
  application_claimed: "Заявку взяли в работу",
  application_return_assignment: "Назначен ответственный за возвращение",
  application_view: "Заявку открыли",
  application_interview_call: "Вызов на обзвон",
  application_identity_transfer_requested: "Подтверждена смена Discord",
  application_identity_access_removed: "Доступ старого Discord закрыт",
  application_identity_transfer_completed: "Персонаж привязан к новому Discord",
  application_role_grant: "Выдача роли",
  application_personal_data_redacted: "Персональные данные удалены",
  interview_invited: "Вызов на обзвон",
  interview_joined: "Кандидат вошёл в голосовой канал",
  interview_left: "Кандидат вышел из голосового канала",
  interview_decision: "Решение по обзвону",
  member_joined: "Вход на сервер",
  member_left: "Выход с сервера",
  member_roles_changed: "Изменение ролей",
  family_roles_revoked: "Снятие ролей после выхода из семьи",
  family_departure_review: "Проверка выхода из семьи",
  member_kicked: "Кик с сервера",
  member_banned: "Бан на сервере",
  member_unbanned: "Бан снят",
  channel_permissions_changed: "Изменение прав канала",
  moderation_flagged: "Создан случай модерации",
  moderation_warned: "Предупреждение участнику",
  moderation_escalated: "Передано модератору",
  moderation_dismissed: "Закрыто без мер",
  moderation_timeout: "Тайм-аут",
  moderation_kick: "Кик с сервера",
  moderation_ban: "Бан на сервере",
  moderation_unban: "Снятие бана",
  moderation_deleted: "Удаление сообщения",
  oauth_login: "Вход в кабинет",
  oauth_logout: "Выход из кабинета",
  activity_rules_update: "Изменение правил начисления",
  ledger_adjustment: "Изменение баланса",
  shop_item_update: "Изменение бонуса",
  shop_purchase: "Оформление бонуса",
  raffle_configure: "Настройка розыгрыша",
  family_report_settings: "Настройка отчёта",
  family_report_manual_queued: "Отчёт поставлен в очередь",
  majestic_roster_join_date_update: "Изменена дата вступления в семью",
  capture_replay_feedback_delivered: "Сообщение по откату доставлено",
  capture_replay_identity_confirmed: "Static ID подтверждён для отката",
  capture_replay_identity_conflict: "Конфликт Static ID в разборе отката",
  capture_replay_identity_remembered: "Связь Static ID сохранена для следующих откатов",
  project_news_saved: "Новость сохранена",
};

const delivery: Record<string, string> = {
  sent: "отправлено",
  blocked: "Discord не разрешил отправку",
  failed: "не доставлено",
  uncertain: "доставка не подтверждена",
  skipped: "не отправлялось",
  unavailable: "недоступно",
};

const results: Record<string, string> = {
  success: "Выполнено",
  sent: "Выполнено",
  failure: "Не выполнено",
  failed: "Не выполнено",
  uncertain: "Нужна сверка в Discord",
  pending: "Ожидает обработки",
  accepted: "Принято",
  rejected: "Отклонено",
  completed: "Завершено",
  dismissed: "Закрыто без мер",
};

const departureResults: Record<string, string> = {
  applied: "Снятие ролей подтверждено в Discord",
  already_clear: "У аккаунта уже нет ролей для снятия",
  partial: "Часть ролей осталась из-за ограничений Discord",
  audit: "Пробная проверка без изменения ролей",
  disabled: "Автоматическое снятие ролей отключено",
  expired: "Срок обработки записи истёк",
  missing_static_id: "Журнал не подтвердил Static ID участника",
  missing_binding: "Нет проверенной связи Static ID с Discord",
  binding_newer_than_log: "Привязка Static ID появилась после записи в журнале",
  binding_changed: "Привязка Static ID изменилась",
  still_in_family: "Участник есть в свежем составе семьи",
  roster_wait: "Назначена повторная проверка состава",
  roster_unconfirmed: "Состав не подтвердил выход за время проверки",
  duplicate: "Запись об этом выходе уже обработана",
  newer_join_event: "В журнале есть более позднее приглашение в семью",
  protected_account: "Роли защищённого аккаунта оставлены",
  new_discord_membership: "В Discord подтверждено более позднее вступление",
  new_discord_family_role: "В Discord подтверждена более поздняя выдача роли GOD",
  discord_hierarchy: "Иерархия Discord не позволяет боту снять роли",
  discord_roles_changed: "Роли изменились во время проверки",
  verification_failed: "Источник или ответ Discord требует проверки",
};

const auditMoscowTime = new Intl.DateTimeFormat("ru-RU", {
  hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "Europe/Moscow",
});

export function auditSourceLabel(event: AuditEvent): string {
  return auditSources[event.source ?? "web"];
}

export function auditActionLabel(event: AuditEvent): string {
  if (event.action === "application_status_changed") {
    const status = event.detail.status;
    if (typeof status === "string" && Object.hasOwn(applicationStatus, status)) {
      return applicationStatus[status as ApplicationStatus].label;
    }
    return "Изменён статус заявки";
  }
  return Object.hasOwn(actions, event.action) ? actions[event.action] : event.action.replaceAll("_", " ");
}

export function auditFacts(event: AuditEvent): string[] {
  if (event.detail.operation === "majestic_departure") {
    const { reason_code, removed_roles, blocked_roles, expected_roles, recheck_until } = event.detail;
    const detail: string[] = [];
    if (typeof reason_code === "string" && Object.hasOwn(departureResults, reason_code)) {
      detail.push(departureResults[reason_code]);
    }
    if (reason_code === "roster_wait" && typeof recheck_until === "number" && Number.isSafeInteger(recheck_until)) {
      const deadline = new Date(recheck_until * 1_000);
      if (recheck_until > 0 && Number.isFinite(deadline.getTime())) {
        detail.push(`Срок проверки — ${auditMoscowTime.format(deadline)} МСК`);
      }
    }
    if (typeof expected_roles === "number" && expected_roles > 0) detail.push(`Можно снять — ${formatNumber(expected_roles)}`);
    if (typeof removed_roles === "number" && removed_roles > 0) detail.push(`Снято ролей — ${formatNumber(removed_roles)}`);
    if (typeof blocked_roles === "number" && blocked_roles > 0) detail.push(`Осталось ролей — ${formatNumber(blocked_roles)}`);
    return detail;
  }
  const { dm_delivery, ticket_delivery, result, duration_seconds } = event.detail;
  const facts: string[] = [];
  if (typeof dm_delivery === "string" && Object.hasOwn(delivery, dm_delivery)) {
    facts.push(`Личное сообщение — ${delivery[dm_delivery]}`);
  }
  if (typeof ticket_delivery === "string" && Object.hasOwn(delivery, ticket_delivery)) {
    facts.push(`Канал заявки — ${delivery[ticket_delivery]}`);
  }
  if (!facts.length && typeof result === "string" && Object.hasOwn(results, result)) {
    facts.push(results[result]);
  }
  if (typeof duration_seconds === "number" && duration_seconds > 0) {
    facts.push(duration_seconds % 60 ? `${formatNumber(duration_seconds)} сек.` : `${formatNumber(duration_seconds / 60)} мин.`);
  }
  return facts;
}
