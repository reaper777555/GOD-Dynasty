import { useEffect, useRef, useState } from "react";
import { Link, useParams, useSearchParams } from "react-router-dom";
import { ApiError, jsonMutation } from "../api/client";
import { useAuth } from "../auth";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { getErrorMessage } from "../lib";
import "./staff-departure-reviews.css";

const pagePath = "/staff/departure-reviews";
const apiPath = "/api/admin/departure-reviews";
const rolePollMs = 4_000;
const rolePollWindowMs = 120_000;
const reviewIdPattern = /^[1-9][0-9]{0,18}$/;
const discordIdPattern = /^[1-9][0-9]{14,19}$/;
const dateFormat = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow",
});
const status = {
  pending: { label: "Нужна проверка", tone: "warning" },
  warn: { label: "Варн подтверждён", tone: "neutral" },
  departure: { label: "Выход подтверждён", tone: "success" },
  returned: { label: "Участник вернулся", tone: "success" },
  superseded: { label: "Проверка закрыта", tone: "neutral" },
} as const;
const sources: Record<string, string> = {
  admin_removed: "Majestic отметил исключение администратором игры.",
  left: "В журнале Majestic появилась запись «Покинул семью».",
  family_removed: "В журнале Majestic появилось событие об увольнении.",
  journal_removed: "В журнале Majestic появилось событие об увольнении.",
  roster_missing: "Участник пропал из подтверждённого состава Majestic.",
};
const outcomes: Record<keyof typeof status, string> = {
  pending: "Семейные роли сохраняются до решения руководства.",
  warn: "Семейные роли сохраняются. Если участник вернётся в состав, проверка закроется автоматически.",
  departure: "Бот снимет семейные роли после сверки свежего состава, если в семье больше нет подтверждённых персонажей участника.",
  returned: "Персонаж снова в подтверждённом составе. Проверка закрыта.",
  superseded: "Данные участника изменились. Актуальные карточки доступны в списке проверок.",
};

type Decision = "warn" | "departure";

const roleResults = {
  applied: { label: "Снятие ролей подтверждено", tone: "success" },
  already_clear: { label: "Семейных ролей уже не было", tone: "success" },
  partial: { label: "Семейные роли сняты частично", tone: "warning" },
  other_character_remains: { label: "В составе оставался подтверждённый персонаж", tone: "neutral" },
  discord_hierarchy: { label: "Discord ограничил снятие ролей", tone: "warning" },
} as const;

const accountingReasons = {
  confirmed: "Баланс подтверждённого периода закрыт.",
  new_membership: "Зафиксирован новый вход или приём. Старое списание остановлено.",
  unattributed_postings: "Найдены операции, которые требуют сверки перед списанием.",
  historical_review: "Перед списанием уже было сохранено решение о новом приёме. Сверьте списание по журналу.",
} as const;

const orderStatuses = {
  pending: "Ожидает решения",
  fulfilled: "Выдан",
  refunded: "Баллы возвращены",
  cancelled: "Отменён",
} as const;

interface DepartureAccounting {
  reason: keyof typeof accountingReasons;
  score: number;
  wallet: number;
  checked_at: number;
  orders: { order_id: string; amount: number; status: keyof typeof orderStatuses; confirmed_at: number | null }[];
}

interface DepartureReview {
  review_id: number;
  user_id: string;
  status: keyof typeof status;
  source: string;
  static_id: string | null;
  display_name: string | null;
  member_name?: string | null;
  first_missing_at: number;
  opened_at: number;
  updated_at: number;
  revision: number;
  resolved_by: string | null;
  resolver_name?: string | null;
  journal_at?: number | null;
  decisions?: { status: Decision; at: number; surface: "web" | "discord" | null }[];
  role_update?: { result: keyof typeof roleResults; checked_at: number; blocked_roles: number } | null;
  role_context?: { roster_observed_at: number | null; reason: "awaiting_roster" | "another_character_present" | null };
  accounting?: DepartureAccounting;
}

interface ReviewList {
  reviews: DepartureReview[];
  has_more: boolean;
}

interface ReviewDetail {
  review: DepartureReview;
}

function ReviewTime({ seconds }: { seconds: number }) {
  const date = new Date(seconds * 1000);
  if (!Number.isFinite(date.getTime())) return <>Нет данных</>;
  return <time dateTime={date.toISOString()}>{dateFormat.format(date)} МСК</time>;
}

function ReviewQueue() {
  const [query, setQuery] = useSearchParams();
  const closed = query.get("scope") === "closed";
  const before = query.get("before");
  const scope = closed ? "closed" : "open";
  const scopedPath = pagePath + (closed ? "?scope=closed" : "");
  const cursor = before && reviewIdPattern.test(before) ? `&before=${before}` : "";
  const { data, loading, error, reload } = useResource<ReviewList>(`${apiPath}?scope=${scope}${cursor}`,
    undefined, { pollIntervalMs: 30_000 });
  const lastReview = data?.reviews.at(-1);

  return <section className="departure-reviews">
    <PageTitle title="Проверки выходов" />
    <div className="departure-reviews__tabs" role="group" aria-label="Статус проверок">
      <Link className="button button--secondary" to={pagePath} aria-current={!closed ? "page" : undefined}>Открытые</Link>
      <Link className="button button--secondary" to={`${pagePath}?scope=closed`} aria-current={closed ? "page" : undefined}>История</Link>
    </div>
    <section className="panel departure-reviews__queue" aria-label={closed ? "История проверок" : "Открытые проверки"}>
      {error ? <ErrorState message={error} onRetry={() => void reload()} /> : !data && loading
        ? <LoadingState label="Загружаем проверки" /> : data?.reviews.length
          ? <ul className="departure-reviews__list">{data.reviews.map(review => <li key={review.review_id}>
            <Link className="departure-reviews__item" to={`${pagePath}/${review.review_id}`}>
              <div className="departure-reviews__item-text">
                <strong>{review.display_name || "Участник GOD"}</strong>
                <small>{review.static_id ? `#${review.static_id} · ` : ""}<ReviewTime seconds={review.first_missing_at} /></small>
              </div>
              <StatusMark {...status[review.status]} />
              <Icon name="arrow" width="18" height="18" />
            </Link>
          </li>)}</ul> : <EmptyState title={closed ? "История пуста" : "Открытых проверок нет"}>
            {closed ? "Здесь появятся закрытые проверки." : "Новые случаи появятся после сверки состава Majestic."}
          </EmptyState>}
      {!error && ((data?.has_more && lastReview) || cursor) ? <div className="departure-reviews__actions departure-reviews__pagination">
        {cursor ? <Link className="button button--secondary" to={scopedPath}>К началу списка</Link> : null}
        {data?.has_more && lastReview ? <Button type="button" variant="secondary" onClick={() =>
          setQuery({ scope, before: String(lastReview.review_id) })}>Более ранние</Button> : null}
      </div> : null}
    </section>
  </section>;
}

function DiscordUserLink({ userId, name, fallback }: { userId: string; name?: string | null; fallback: string }) {
  const label = name || fallback;
  if (!discordIdPattern.test(userId)) return <>{label}</>;
  return <a className="departure-reviews__profile-link" href={`https://discord.com/users/${userId}`}
    target="_blank" rel="noreferrer">
    <span>{label}</span><Icon name="arrow" width="14" height="14" aria-hidden="true" />
  </a>;
}

function ReviewTimeline({ review }: { review: DepartureReview }) {
  const firstTitle = review.journal_at === review.first_missing_at ? "Событие в журнале Majestic" : "Первый сигнал об отсутствии";
  const events: { title: string; at: number; detail: string | null }[] = [
    { title: firstTitle, at: review.first_missing_at, detail: null },
  ];
  if (review.journal_at != null && review.journal_at !== review.first_missing_at) {
    events.push({ title: "Событие в журнале Majestic", at: review.journal_at, detail: null });
  }
  if (review.opened_at !== review.first_missing_at) {
    events.push({ title: "Карточка открыта", at: review.opened_at, detail: null });
  }
  for (const decision of review.decisions ?? []) {
    events.push({ title: decision.status === "warn" ? "Варн отмечен" : "Решение о выходе", at: decision.at,
      detail: decision.surface === "discord" ? "Решение в Discord" : decision.surface === "web" ? "Решение на сайте" : null });
  }
  if (!review.decisions?.length && review.resolved_by && (review.status === "warn" || review.status === "departure")) {
    events.push({ title: "Решение принято", at: review.updated_at, detail: null });
  }
  if (review.status === "returned" || review.status === "superseded") {
    events.push({ title: review.status === "returned" ? "Возвращение в состав" : "Карточка закрыта", at: review.updated_at, detail: null });
  }
  return <section aria-labelledby="departure-review-timeline">
    <h3 id="departure-review-timeline">Хронология</h3>
    <ol className="departure-reviews__timeline">
      {events.sort((a, b) => a.at - b.at).map(event => <li key={event.title}>
        <div><strong>{event.title}</strong>{event.detail ? <small>{event.detail}</small> : null}</div>
        <ReviewTime seconds={event.at} />
      </li>)}
    </ol>
  </section>;
}

function ReviewRoles({ review }: { review: DepartureReview }) {
  if (review.status !== "departure") {
    return <Notice tone={review.status === "pending" ? "warning" : "info"}>{outcomes[review.status]}</Notice>;
  }
  const update = review.role_update;
  const result = update ? roleResults[update.result] : null;
  const roleContext = review.role_context;
  return <section className="departure-reviews__roles" aria-labelledby="departure-review-roles">
    <h3 id="departure-review-roles">Семейные роли в Discord</h3>
    {update && result ? <>
      <StatusMark {...result} />
      <p>Роли проверены <ReviewTime seconds={update.checked_at} />
        {update.blocked_roles > 0 ? <> · Ролей с ограничением: {update.blocked_roles}</> : null}</p>
      {update.result === "discord_hierarchy" || update.result === "partial"
        ? <p>Проверьте права бота и расположение его роли в Discord.</p> : null}
    </> : <>
      <StatusMark label="Подтверждения пока нет" tone="neutral" />
      <p>{roleContext?.reason === "awaiting_roster" ? "Бот ждёт свежего состава Majestic после решения."
        : roleContext?.reason === "another_character_present"
          ? "Свежий состав подтверждает, что у участника остался другой привязанный персонаж."
          : "Ждём результата проверки ролей в Discord."} Карточка обновится автоматически.</p>
    </>}
    {roleContext?.roster_observed_at != null
      ? <p>Состав Majestic подтверждён <ReviewTime seconds={roleContext.roster_observed_at} /></p> : null}
  </section>;
}

function ReviewAccounting({ accounting, canManageEconomy }: { accounting: DepartureAccounting; canManageEconomy: boolean }) {
  const settled = accounting.reason === "confirmed";
  const changed = settled || accounting.reason === "historical_review";
  const number = new Intl.NumberFormat("ru-RU");
  return <section className="departure-reviews__roles" aria-labelledby="departure-review-accounting">
    <h3 id="departure-review-accounting">Баланс и заказы</h3>
    <StatusMark label={settled ? "Расчёт подтверждён" : "Нужна сверка баланса"} tone={settled ? "success" : "warning"} />
    <p>{accountingReasons[accounting.reason]} <ReviewTime seconds={accounting.checked_at} /></p>
    <dl className="departure-reviews__facts">
      <div><dt>{changed ? "Баланс общего счёта перед закрытием" : "Общий счёт по данным сверки"}</dt><dd>{number.format(accounting.score)}</dd></div>
      <div><dt>{changed ? "Баланс кошелька перед закрытием" : "Кошелёк по данным сверки"}</dt><dd>{number.format(accounting.wallet)}</dd></div>
    </dl>
    {canManageEconomy && !settled ? <Link to="/staff/adjustments">Сверить начисления</Link> : null}
    {accounting.orders.length ? <ul className="departure-reviews__timeline">
      {accounting.orders.map(order => <li key={order.order_id}>
        <div>
          <strong>Заказ {order.order_id.slice(0, 8)} · {number.format(order.amount)} баллов</strong>
          <small>Ожидал выдачи при завершении членства. {orderStatuses[order.status]}.</small>
        </div>
        {order.confirmed_at != null ? <ReviewTime seconds={order.confirmed_at} /> : null}
      </li>)}
    </ul> : null}
    {canManageEconomy && accounting.orders.some(order => order.status === "pending") ? <Link to="/staff/orders">Проверить выдачу</Link> : null}
  </section>;
}

function ReviewCard({ reviewId, viewerId }: { reviewId: string; viewerId: string }) {
  const detailPath = `${apiPath}/${reviewId}`;
  const [checkingRoles, setCheckingRoles] = useState(false);
  const resource = useResource<ReviewDetail>(detailPath, undefined, { pollIntervalMs: 25_000, live: !checkingRoles });
  const { me, refresh } = useAuth();
  const [saved, setSaved] = useState<DepartureReview | null>(null);
  const [confirmRevision, setConfirmRevision] = useState<number | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const sending = useRef(false);
  const loaded = resource.data?.review;
  const review = loaded && saved && saved.revision > loaded.revision ? saved : loaded;
  const waitingRevision = review?.status === "departure" && !review.role_update ? review.revision : null;
  const { reload } = resource;

  // The role receipt can arrive without a decision revision change. Pause the regular poll while checking.
  useEffect(() => {
    setCheckingRoles(waitingRevision !== null);
    if (waitingRevision === null) return;
    const deadline = performance.now() + rolePollWindowMs;
    let active = true;
    let timer = window.setTimeout(checkRoles, rolePollMs);
    async function checkRoles() {
      if (performance.now() >= deadline) {
        setCheckingRoles(false);
        return;
      }
      if (document.visibilityState === "visible") await reload();
      if (active) timer = window.setTimeout(checkRoles, rolePollMs);
    }
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, [waitingRevision, reload]);

  async function submit(decision: Decision, revision: number) {
    if (sending.current) return;
    sending.current = true;
    setPending(true);
    setError(null);
    setConfirmRevision(null);
    try {
      const result = await jsonMutation<ReviewDetail>(`${detailPath}/decision`, "POST", { decision, revision, confirmed: true });
      setSaved(result.review);
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) {
        setError("Карточка уже изменилась. Сверьте обновлённые данные перед решением.");
      } else {
        setError(getErrorMessage(failure));
        if (failure instanceof ApiError && (failure.status === 401 || failure.status === 403)) void refresh();
      }
      await resource.reload();
    } finally {
      sending.current = false;
      setPending(false);
    }
  }

  let card;
  if (resource.error && waitingRevision === null) card = <ErrorState message={resource.error} onRetry={() => void resource.reload()} />;
  else if (!review) card = <LoadingState label="Загружаем карточку" />;
  else {
    const canDecide = review.user_id !== viewerId && (review.status === "pending" || review.status === "warn");
    const confirming = canDecide && confirmRevision === review.revision;
    card = <article className="panel departure-reviews__card" aria-labelledby="departure-review-person">
      <header className="departure-reviews__card-header">
        <div>
          <h2 id="departure-review-person">{review.display_name || "Участник GOD"}</h2>
          <p>{review.static_id ? `Static ID #${review.static_id} · ` : ""}Проверка № {review.review_id}</p>
        </div>
        <StatusMark {...status[review.status]} />
      </header>
      <p>{Object.hasOwn(sources, review.source) ? sources[review.source] : "Бот обнаружил изменение в составе Majestic."}</p>
      <dl className="departure-reviews__facts">
        <div><dt>Участник в Discord</dt><dd><DiscordUserLink userId={review.user_id} name={review.member_name}
          fallback="Открыть профиль" /></dd></div>
        {review.resolved_by ? <div><dt>Решение принял</dt><dd><DiscordUserLink userId={review.resolved_by}
          name={review.resolver_name} fallback="Ответственный сотрудник" /></dd></div> : null}
      </dl>
      <ReviewTimeline review={review} />
      <ReviewRoles review={review} />
      {review.accounting ? <ReviewAccounting accounting={review.accounting} canManageEconomy={me?.permissions.economy_admin === true} /> : null}
      {error ? <Notice tone="error">{error}</Notice> : null}
      {pending ? <p role="status">Сохраняем решение…</p> : null}
      {!canDecide && review.user_id === viewerId && (review.status === "pending" || review.status === "warn")
        ? <p>Решение по вашей карточке принимает другой руководитель.</p> : null}
      {confirming ? <section className="departure-reviews__confirm" aria-labelledby="departure-confirm-title">
        <h3 id="departure-confirm-title">Подтвердить выход участника?</h3>
        <p>{outcomes.departure}</p>
        <div className="departure-reviews__actions">
          <Button type="button" variant="secondary" autoFocus onClick={() => setConfirmRevision(null)}>Отмена</Button>
          <Button type="button" variant="danger" onClick={() => void submit("departure", review.revision)}>Да, подтвердить выход</Button>
        </div>
      </section> : canDecide ? <div className="departure-reviews__actions">
        {review.status === "pending" ? <Button type="button" disabled={pending}
          onClick={() => void submit("warn", review.revision)}>Это варн — сохранить роли</Button> : null}
        <Button type="button" variant="secondary" disabled={pending} onClick={() => {
          setError(null);
          setConfirmRevision(review.revision);
        }}>Подтвердить выход</Button>
      </div> : null}
    </article>;
  }

  return <section className="departure-reviews">
    <Link className="departure-reviews__back" to={pagePath}><Icon name="arrow" width="16" height="16" />Все проверки</Link>
    <PageTitle title="Проверки выходов" />
    {card}
  </section>;
}

export function StaffDepartureReviewsPage() {
  const { me } = useAuth();
  const { reviewId } = useParams();
  if (!me?.permissions.departure_reviews) return <section className="panel departure-reviews">
    <PageTitle title="Недостаточно прав" />
    <p>Проверки выходов доступны руководству GOD Dynasty.</p>
    <Link className="button button--secondary" to="/staff">К управлению</Link>
  </section>;
  if (reviewId && !reviewIdPattern.test(reviewId)) return <section className="panel departure-reviews">
    <PageTitle title="Проверка не найдена" />
    <Link className="button button--secondary" to={pagePath}>Все проверки</Link>
  </section>;
  return reviewId ? <ReviewCard key={reviewId} reviewId={reviewId} viewerId={me.user.id} /> : <ReviewQueue />;
}
