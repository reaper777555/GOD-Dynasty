import { useState } from "react";
import { jsonMutation } from "../api/client";
import { Link } from "react-router-dom";
import { useAuth } from "../auth";
import { Icon } from "../components/icons";
import { ErrorState, LoadingState, Notice, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { staffSections, visibleStaffNavigation } from "../layouts/AppLayout";
import { formatDuration } from "../lib";
import { siteBrandAssets } from "../siteDesign";
import "./staff-overview.css";

const shortcuts = [
  "/staff/applications",
  "/staff/support",
  "/staff/tasks",
  "/staff/gatherings",
  "/staff/recruitment",
] as const;

const shortcutNotes: Record<(typeof shortcuts)[number], string> = {
  "/staff/applications": "Очередь и архив кандидатов",
  "/staff/support": "Обращения участников и исправление Static ID",
  "/staff/tasks": "Работа команды, сроки и обсуждения",
  "/staff/gatherings": "Отметки присутствия и история сборов",
  "/staff/recruitment": "Отчёты по работе с кандидатами",
};

const queueTitles = {
  leave_requests: "Отпуска на рассмотрении",
  unassigned_applications: "Заявки без ответственного",
  pending_roles: "Ожидают FQ",
  departure_reviews: "Проверки выходов",
  application_cards: "Карточки заявок в Discord",
  role_removals: "Снятие семейных ролей",
  blocked_nicknames: "Синхронизация ников",
  capture_publications: "Карточки сборов в Discord",
  capture_result_reviews: "Итоги каптов на сверку",
  automatic_report: "Доставка сводки",
  recruitment_cases: "Проверки привязки и доступа",
  majestic_sources: "Обновление данных Majestic",
} as const;

const retryTime = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow",
});

interface StaffOverviewQueues {
  as_of: number;
  queues: {
    id: keyof typeof queueTitles;
    total: number;
    items: {
      id: string;
      title: string;
      assignee: string | null;
      wait_since: number | null;
      href: string;
      note: string | null;
      observed_at?: number | null;
      retry_at?: number | null;
      review_revision?: number;
      next_step?: string | null;
    }[];
  }[];
}

function AttentionQueues() {
  const { data, loading, error, reload } = useResource<StaffOverviewQueues>(
    "/api/staff/overview", undefined, { pollIntervalMs: 30_000 },
  );
  const [reviewing, setReviewing] = useState<string | null>(null);
  const [reviewError, setReviewError] = useState<string | null>(null);
  async function reviewCard(id: string, revision: number) {
    if (reviewing !== null) return;
    setReviewing(id);
    setReviewError(null);
    try {
      await jsonMutation(`/api/staff/gatherings/${encodeURIComponent(id)}/review-announcement`, "POST", { revision });
      await reload();
    } catch (error) {
      setReviewError(error instanceof Error ? error.message : "Не удалось проверить карточку в Discord.");
    } finally {
      setReviewing(null);
    }
  }
  const visibleQueues = data?.queues.filter(queue => queue.total > 0) ?? [];

  return <section aria-labelledby="staff-overview-attention">
    <h2 id="staff-overview-attention">Требует внимания</h2>
    {reviewError && <p role="alert">{reviewError}</p>}
    {error ? <ErrorState message={error} onRetry={() => void reload()} />
      : loading && !data ? <LoadingState label="Проверяем очереди" />
      : !data || visibleQueues.length === 0 ? <Notice>Открытых задач нет.</Notice>
      : <div className="staff-overview__attention-grid">
        {visibleQueues.map(queue => <section className="staff-overview__group" key={queue.id}
          aria-labelledby={`staff-overview-queue-${queue.id}`}>
          <h3 id={`staff-overview-queue-${queue.id}`}>
            {queueTitles[queue.id]} <span className="staff-overview__queue-count">{queue.total}</span>
          </h3>
          <ul>
            {queue.items.map(item => {
              const details = <>
                <span>
                  <strong>{item.title}</strong>
                  <small>{item.assignee ?? "Ответственный не назначен"}{item.note ? ` · ${item.note}` : ""}</small>
                  {item.observed_at === null ? <small>Подтверждённое обновление пока неизвестно</small>
                    : item.observed_at != null ? <small>Последнее подтверждение <time dateTime={
                      new Date(item.observed_at * 1000).toISOString()
                    }>{retryTime.format(item.observed_at * 1000)} МСК</time></small> : null}
                  {item.next_step && <small>{item.next_step}</small>}
                  {item.retry_at != null && <small className="staff-overview__queue-retry">
                    {item.retry_at > data.as_of
                      ? <>Повтор <time dateTime={new Date(item.retry_at * 1000).toISOString()}>{retryTime.format(item.retry_at * 1000)} МСК</time></>
                      : "Готово к повторной попытке"}
                  </small>}
                </span>
                <span className="staff-overview__queue-age" title="Время ожидания">
                  {item.wait_since == null ? "—" : formatDuration(Math.max(0, data.as_of - item.wait_since))}
                </span>
                <Icon name="arrow" width="16" height="16" aria-hidden="true" />
              </>;
              return <li key={item.id}>
                {item.href.startsWith("https://discord.com/users/")
                  ? <a className="staff-overview__queue-link" href={item.href} target="_blank" rel="noreferrer">{details}</a>
                  : item.href === "/staff/majestic-recovery"
                    ? <a className="staff-overview__queue-link" href={item.href}>{details}</a>
                    : <Link className="staff-overview__queue-link" to={item.href}>{details}</Link>}
                {queue.id === "capture_publications" && item.review_revision != null && <button type="button"
                  disabled={reviewing !== null}
                  title="Проверить удаление карточки в Discord и убрать это исключение. История сбора сохранится."
                  onClick={() => void reviewCard(item.id, item.review_revision!)}>
                  {reviewing === item.id ? "Проверяем…" : "Проверить и закрыть"}
                </button>}
              </li>;
            })}
          </ul>
        </section>)}
      </div>}
  </section>;
}

export function StaffOverviewPage() {
  const { me } = useAuth();
  if (!me) return null;

  const permissions = me.permissions;
  const navigation = visibleStaffNavigation(permissions.economy_admin,
    permissions.superadmin, permissions.leadership, permissions.task_board,
    false, permissions.roster_link_primary, permissions.departure_reviews);
  const featured = shortcuts.flatMap((path) => {
    const item = navigation.find(({ to }) => to === path);
    return item ? [{ ...item, note: shortcutNotes[path] }] : [];
  }).slice(0, 4);
  const featuredPaths = new Set(featured.map(({ to }) => to));

  return <div className="staff-overview">
    <header className="staff-overview__hero">
      <div>
        <h1>Управление GOD</h1>
        <div className="staff-overview__state">
          <StatusMark tone={permissions.roles_verified ? "success" : "warning"}
            label={permissions.roles_verified ? "Роли Discord подтверждены" : "Проверка Discord недоступна"} />
          <StatusMark tone={me.shadow_mode ? "warning" : "neutral"}
            label={me.shadow_mode ? "Безопасный режим" : "Начисления активны"} />
        </div>
      </div>
      <img src={siteBrandAssets.mark} alt="" width="110" height="106" />
    </header>

    <AttentionQueues />

    <section aria-labelledby="staff-overview-shortcuts">
      <h2 id="staff-overview-shortcuts">Быстрые переходы</h2>
      <ul className="staff-overview__shortcuts">
        {featured.map((item) => <li key={item.to}>
          <Link to={item.to}>
            <Icon name={item.icon} width="22" height="22" />
            <span><strong>{item.label}</strong><small>{item.note}</small></span>
            <Icon name="arrow" width="16" height="16" />
          </Link>
        </li>)}
      </ul>
    </section>

    <nav className="staff-overview__sections" aria-label="Другие разделы управления">
      {staffSections.map((section) => {
        const items = navigation.filter((item) => item.section === section && !featuredPaths.has(item.to));
        return items.length ? <section className="staff-overview__group" key={section} aria-label={section}>
          <h2>{section}</h2>
          <ul>
            {items.map((item) => <li key={item.to}><Link to={item.to}>
              <Icon name={item.icon} width="17" height="17" />
              <span>{item.label}</span>
              <Icon name="arrow" width="14" height="14" />
            </Link></li>)}
          </ul>
        </section> : null;
      })}
    </nav>
  </div>;
}
