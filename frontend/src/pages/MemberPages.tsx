import { Fragment, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useAuth } from "../auth";
import { Icon, type IconName } from "../components/icons";
import {
  ArrowLink,
  Button,
  EmptyState,
  ErrorState,
  LoadingState,
  Metric,
  Notice,
  PageTitle,
  StatusMark,
  TableScroll,
} from "../components/ui";
import { useResource, type ResourceState } from "../hooks";
import { useSiteDesign, type OverviewSection } from "../siteDesign";
import {
  formatDate,
  formatDuration,
  formatNumber,
  reasonLabel,
} from "../lib";
import type {
  ActivityAwardProgress,
  ActivityResponse,
  ActivityRow,
  GiveawaysResponse,
  LedgerEntry,
  LedgerResponse,
  Period,
  RewardsResponse,
} from "../types";
import { MemberProfile } from "./MemberProfile";
import { BonusShop, OrderReceipt, orderReceiptPath } from "./BonusShop";
import "./member-award-progress.css";
import { giveawayStatus, giveawayTime, giveawayWinners } from "./GiveawayCards";
import { MemberGiveaways } from "./MemberGiveaways";
import { MemberNextGathering } from "./MemberNextGathering";
import "./member-overview.css";

const dashboardLinks: Array<{ to: string; label: string; icon: IconName; permission?: "member" }> = [
  { to: "/roster?tab=majestic", label: "Состав семьи", icon: "applications", permission: "member" },
  { to: "/dashboard/majestic-family?tab=garage", label: "Гараж семьи", icon: "orders", permission: "member" },
  { to: "/marketplace", label: "Маркетплейс", icon: "shop" },
];

interface TradeHelperRelease {
  available: boolean;
  version?: string;
  size_bytes?: number;
  legacy_available?: boolean;
}

function TradeHelperDownload() {
  const { data, loading, error, reload } = useResource<TradeHelperRelease>("/api/me/tradehelper");
  if (loading || (!error && !data?.available)) return null;

  const available = data?.available === true && !error;
  const details = [data?.version && `Версия ${data.version}`,
    data?.size_bytes && `${formatNumber(Math.round(data.size_bytes / 100_000) / 10)} МБ`].filter(Boolean).join(" · ");
  return <section className="panel tradehelper-download" aria-labelledby="tradehelper-download-title">
    <div>
      <h2 id="tradehelper-download-title">TradeHelper</h2>
      {available ? <>
        <p>Приложение для торговли на Majestic RP. Для активации нужна лицензия TradeHelper.</p>
        {details ? <p className="tradehelper-download__details">{details}</p> : null}
      </> : <p role="status">Скачивание пока недоступно.</p>}
      {available && data?.legacy_available !== undefined ? <p className="tradehelper-download__details">В приложении нажмите «Подключить через GOD».</p> : null}
      {available && data?.legacy_available === true ? <p className="tradehelper-download__details">
        <a className="text-link" href="/api/me/tradehelper/legacy/download" download>Скачать предыдущую версию</a>
      </p> : null}
    </div>
    {available ? <a className="button button--primary" href="/api/me/tradehelper/download" download>
      Скачать TradeHelper для Windows
    </a> : error ? <Button variant="secondary" onClick={() => void reload()}>Повторить</Button> : null}
  </section>;
}

const memberGiveawaysPath = "/api/me/giveaways";

function activityByDay({ today, rows }: ActivityResponse): ActivityRow[] {
  const history = rows.filter((row) => row.activity_date !== today.activity_date);
  return today.total_score || today.text_messages || today.voice_seconds ? [today, ...history] : history;
}

function DashboardGiveaways({ resource, canSeeGiveaways, userId }: {
  resource: ResourceState<GiveawaysResponse>;
  canSeeGiveaways: boolean;
  userId: string;
}) {
  const round = resource.data?.giveaways?.[0];
  const roundStatus = round ? giveawayStatus(round) : null;
  return <section className="panel">
    <header className="panel__header"><h2>Розыгрыши</h2>{canSeeGiveaways ? <ArrowLink to="/raffle">Подробнее</ArrowLink> : null}</header>
    {!canSeeGiveaways ? <p>Розыгрыши доступны участникам семьи GOD.</p> : null}
    {resource.loading && !resource.data ? <LoadingState /> : null}
    {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
    {round && roundStatus ? <div className="raffle-mini">
      <StatusMark label={giveawayWinners(round).some(winner => winner.user_id === userId) ? "Вы выиграли" : round.joined && round.status === "open" ? "Вы участвуете" : roundStatus.label} tone={roundStatus.tone} />
      <strong>{round.prize_title}</strong>
      <time dateTime={round.draw_at}>{giveawayTime(round.draw_at)}</time>
    </div> : null}
    {resource.data && !round ? <p>Откройте объявление о розыгрыше в Discord и нажмите «Участвовать».</p> : null}
  </section>;
}

function AwardProgress({ label, unit, award }: { label: string; unit: "messages" | "time"; award: ActivityAwardProgress }) {
  const format = unit === "messages" ? formatNumber : formatDuration;
  const next = award.next_units;
  const remaining = next === null ? null : `${format(next)}${unit === "messages" ? " сообщ." : ""}`;
  return <div className="member-award-progress__source">
    <div><strong>{label}</strong><small>{formatNumber(award.earned)} из {formatNumber(award.daily_cap)} баллов</small></div>
    <p>Засчитано для баллов · {format(award.eligible)}{unit === "messages" ? " сообщ." : ""}</p>
    {next !== null ? <>
      <progress max={award.units_per_award} value={award.units_per_award - next} aria-label={`До следующего начисления · ${label}`} />
      <p>До +{formatNumber(award.next_points)} балл. · {remaining}</p>
    </> : <p>{award.enabled ? "Дневной лимит исчерпан" : "Начисление отключено"}</p>}
  </div>;
}

function MemberAwardProgress({ progress }: { progress: NonNullable<ActivityResponse["progress"]> }) {
  return <div className="member-award-progress" aria-label="Начисление за сегодня">
    <AwardProgress label="Чат" unit="messages" award={progress.text} />
    <AwardProgress label="Голос" unit="time" award={progress.voice} />
  </div>;
}

function MemberBonusGoal({ userId, wallet }: { userId: string; wallet: number }) {
  const storageKey = `god.bonus-goal:${userId}`;
  const [selected, setSelected] = useState(() => {
    try { return window.localStorage.getItem(storageKey) ?? ""; }
    catch { return ""; }
  });
  const rewards = useResource<RewardsResponse>("/api/public/rewards", undefined, { pollIntervalMs: 30_000 });
  const items = rewards.data?.items;
  const available = Array.isArray(items) ? items.filter(item => item.stock === null || item.stock > 0) : [];
  const goal = available.find(item => item.item_id === selected);
  const missing = goal ? Math.max(0, goal.price - wallet) : 0;

  function selectGoal(itemId: string) {
    setSelected(itemId);
    try {
      if (itemId) window.localStorage.setItem(storageKey, itemId);
      else window.localStorage.removeItem(storageKey);
    } catch {
      // The goal remains selected in this tab if browser storage is unavailable.
    }
  }

  if (!available.length) return null;
  return <div className="member-award-progress__source member-bonus-goal">
    <label htmlFor="member-bonus-goal">Цель в магазине</label>
    <select id="member-bonus-goal" value={goal?.item_id ?? ""} onChange={event => selectGoal(event.target.value)}>
      <option value="">Выбрать бонус</option>
      {available.map(item => <option key={item.item_id} value={item.item_id}>{item.name} · {formatNumber(item.price)} балл.</option>)}
    </select>
    {goal ? <p>{missing ? `До бонуса · ${formatNumber(missing)} балл.` : "Баллов хватает"} <Link to="/shop">Открыть бонусы</Link></p> : null}
  </div>;
}

function dashboardWeek({ today, rows }: ActivityResponse) {
  const scores = new Map(rows.map(row => [row.activity_date, row.total_score]));
  scores.set(today.activity_date, today.total_score);
  // Date-only values in the API refer to the server's calendar, regardless of browser timezone.
  const end = Date.parse(today.activity_date);
  return Array.from({ length: 7 }, (_, index) => {
    const date = new Date(end - (6 - index) * 86_400_000).toISOString().slice(0, 10);
    return { date, score: scores.get(date) };
  });
}

export function DashboardPage() {
  const { me } = useAuth();
  const { design } = useSiteDesign();
  const activity = useResource<ActivityResponse>("/api/me/activity?period=7d");
  const canSeeGiveaways = me?.permissions.giveaways_member ?? me?.permissions.member;
  const raffle = useResource<GiveawaysResponse>(canSeeGiveaways ? memberGiveawaysPath : null, undefined, { pollIntervalMs: 30_000 });
  if (!me) return null;

  const today = activity.data?.today;
  const week = activity.data ? dashboardWeek(activity.data) : [];
  const scores = week.flatMap(day => day.score === undefined ? [] : [day.score]);
  const weekScore = scores.length ? formatNumber(scores.reduce((sum, score) => sum + score, 0)) : "—";
  const peakScore = Math.max(1, ...scores);
  const dailyPending = activity.loading && !today ? "…" : "—";
  const order = design.dashboard_order;
  const shortcutIndex = order.indexOf("shortcuts");
  const sideColumn = order[shortcutIndex + 1] === "activity" && order[shortcutIndex + 2] === "raffle";
  const download = <TradeHelperDownload key={me.user.id} />;
  const blocks = {
    profile: <MemberProfile />,
    metrics: <section className="metric-grid" aria-label="Основные показатели">
        <Metric label="Общий счёт" value={formatNumber(me.balances.score)} note="Не расходуется" />
        <Metric label="Баллы на бонусы" value={formatNumber(me.balances.wallet)} note="Доступно" />
        <Metric label="Время в голосе сегодня" value={today ? formatDuration(today.voice_seconds) : dailyPending} />
        <Metric label="Сообщения сегодня" value={today ? formatNumber(today.text_messages) : dailyPending} />
      </section>,
    shortcuts: <>
      <nav className="dashboard-shortcut-block" aria-label="Быстрые переходы">
        <div className="dashboard-shortcuts">
          {dashboardLinks.filter(({ permission }) => !permission || me.permissions[permission]).map(({ to, label, icon }) =>
            <Link key={to} to={to} reloadDocument={to === "/marketplace"}><Icon name={icon} width="18" height="18" /><span>{label}</span><Icon name="arrow" /></Link>)}
        </div>
      </nav>
      {sideColumn ? null : download}
    </>,
    activity: <section className="panel">
          <header className="panel__header"><h2>Активность</h2><ArrowLink to="/activity">Все дни</ArrowLink></header>
          <dl className="dashboard-activity-totals">
            <div><dt>Баллы за 7 дней</dt><dd>{activity.loading && !activity.data ? "…" : weekScore}</dd></div>
            {today ? <div><dt>Баллы за сегодня</dt><dd>{formatNumber(today.total_score)}</dd></div> : null}
          </dl>
          {activity.loading ? <LoadingState /> : null}
          {activity.error ? <ErrorState message={activity.error} onRetry={() => void activity.reload()} /> : null}
          {activity.data?.progress ? <MemberAwardProgress progress={activity.data.progress} /> : null}
          <MemberBonusGoal key={me.user.id} userId={me.user.id} wallet={me.balances.wallet} />
          {week.length ? (
            <div className="activity-spark" aria-label="Активность за последние дни" style={{ "--activity-days": week.length } as React.CSSProperties}>
              {week.map(({ date, score }) => (
                <div key={date}>
                  <span className="activity-spark__bar" aria-hidden="true" style={{ "--value": `${((score ?? 0) / peakScore) * 100}%` } as React.CSSProperties}>
                    {score ? <i /> : null}
                  </span>
                  <strong aria-label={score === undefined ? "Нет данных" : undefined}>{score ?? "—"}</strong>
                  <time dateTime={date}>{date.slice(8)}.{date.slice(5, 7)}</time>
                </div>
              ))}
            </div>
          ) : null}
        </section>,
    raffle: <DashboardGiveaways resource={raffle} canSeeGiveaways={Boolean(canSeeGiveaways)} userId={me.user.id} />,
  };
  const pairedBlock = (section: OverviewSection | undefined) => section === "activity" || section === "raffle";
  return <div className="dashboard-overview">
    {order.map((section, index) => {
      if (!pairedBlock(section)) return <Fragment key={section}>{blocks[section]}
        {section === "metrics" && me.permissions.gatherings_member ? <MemberNextGathering key={me.user.id} /> : null}
      </Fragment>;
      if (pairedBlock(order[index - 1])) return null;
      const next = order[index + 1];
      const pair = pairedBlock(next);
      return <div key={section} className={pair ? "dashboard-grid" : "dashboard-grid dashboard-grid--single"}>
        {blocks[section]}{sideColumn ? <div className="dashboard-side">{download}{blocks.raffle}</div> : pair ? blocks[next] : null}
      </div>;
    })}
  </div>;
}

const periodOptions: Array<{ value: Period; label: string }> = [
  { value: "7d", label: "7 дней" },
  { value: "30d", label: "30 дней" },
  { value: "all", label: "Всё время" },
];

function TodayActivity({ row }: { row: ActivityRow }) {
  return (
    <section className="metric-grid metric-grid--compact" aria-label="Активность сегодня">
      <Metric label="Сообщения сегодня" value={formatNumber(row.text_messages)} note={`Баллы за сообщения · ${formatNumber(row.text_score)}`} />
      <Metric label="Время в голосе сегодня" value={formatDuration(row.voice_seconds)} note={`Баллы за голос · ${formatNumber(row.voice_score)}`} />
      <Metric label="Итого баллов сегодня" value={formatNumber(row.total_score)} />
    </section>
  );
}

export function ActivityPage() {
  const [period, setPeriod] = useState<Period>("30d");
  const resource = useResource<ActivityResponse>(`/api/me/activity?period=${period}`);
  const rows = resource.data ? activityByDay(resource.data) : [];
  const current = resource.data?.today;
  const messages = rows.reduce((sum, row) => sum + row.text_messages, 0);
  const seconds = rows.reduce((sum, row) => sum + row.voice_seconds, 0);
  const total = rows.reduce((sum, row) => sum + row.total_score, 0);
  return (
    <>
      <PageTitle title="Активность" description="Данные за сегодня обновляются по мере активности." actions={
        <div className="segmented" role="group" aria-label="Период активности">{periodOptions.map((option) => <button key={option.value} type="button" aria-pressed={period === option.value} onClick={() => setPeriod(option.value)}>{option.label}</button>)}</div>
      } />
      {current ? <TodayActivity row={current} /> : null}
      {resource.data?.progress ? <section className="panel"><h2>Следующее начисление</h2><MemberAwardProgress progress={resource.data.progress} /></section> : null}
      <section className="metric-grid metric-grid--compact">
        <Metric label="Баллы за период" value={formatNumber(total)} />
        <Metric label="Сообщения за период" value={formatNumber(messages)} />
        <Metric label="Время в голосе за период" value={formatDuration(seconds)} />
      </section>
      <section className="panel">
        {resource.loading ? <LoadingState /> : null}
        {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
        {resource.data && !rows.length ? <EmptyState title="Нет данных за период">Выберите другой период или дождитесь обновления активности.</EmptyState> : null}
        {rows.length ? (
          <TableScroll label="Подробная активность">
            <table><thead><tr><th>Дата</th><th>Текст</th><th>Голос</th><th>Сообщения</th><th>Время в голосе</th><th>Итого</th></tr></thead><tbody>
              {rows.map((row) => <tr key={row.activity_date}><td>{formatDate(row.activity_date)}</td><td>+{row.text_score}</td><td>+{row.voice_score}</td><td>{row.text_messages}</td><td>{formatDuration(row.voice_seconds)}</td><td><strong>{row.total_score}</strong></td></tr>)}
            </tbody></table>
          </TableScroll>
        ) : null}
      </section>
      <Notice>В статистике видны сообщения из учитываемых каналов. Для баллов действует минимальный интервал между сообщениями.</Notice>
    </>
  );
}

function LedgerTable({ entries, empty }: { entries: LedgerEntry[]; empty: string }) {
  if (!entries.length) return <EmptyState title="История пока пуста">{empty}</EmptyState>;
  return (
    <TableScroll label="История операций"><table><thead><tr><th>Дата</th><th>Операция</th><th>Основание</th><th>Изменение</th></tr></thead><tbody>
      {entries.map((entry) => {
        const purchase = entry.reference_type === "shop_order_debit";
        const refund = entry.reference_type === "shop_order_refund";
        const order = (purchase || refund) && /^[A-Za-z0-9][A-Za-z0-9-]{0,63}$/.test(entry.reference_id);
        return <tr key={entry.entry_id}>
          <td>{formatDate(entry.created_at, true)}</td>
          <td>{purchase ? "Покупка бонуса" : refund ? "Возврат за бонус" : reasonLabel(entry.reason)}</td>
          <td className="text-muted">{order ? <Link to={orderReceiptPath(entry.reference_id)}>Чек заказа</Link> : entry.reference_id || "—"}</td>
          <td className={entry.amount >= 0 ? "amount-positive" : "amount-negative"}>{entry.amount >= 0 ? "+" : ""}{formatNumber(entry.amount)}</td>
        </tr>;
      })}
    </tbody></table></TableScroll>
  );
}

export function WalletPage() {
  const { me } = useAuth();
  const resource = useResource<LedgerResponse>("/api/me/ledger");
  const [tab, setTab] = useState<"wallet" | "points">("wallet");
  if (!me) return null;
  return (
    <>
      <PageTitle title="Счета и история" description="Общий счёт фиксирует вклад в семью. Кошелёк получает те же начисления, но может расходоваться." />
      <section className="balance-pair">
        <div><span>Общий счёт</span><strong>{formatNumber(me.balances.score)}</strong><p>Никогда не уменьшается из-за покупок.</p></div>
        <div className="balance-pair__wallet"><span>Кошелёк</span><strong>{formatNumber(me.balances.wallet)}</strong><p>Доступен для наград в витрине.</p></div>
      </section>
      <section className="panel">
        <div className="panel__toolbar"><div className="segmented" role="tablist" aria-label="Выбор счёта"><button type="button" role="tab" aria-selected={tab === "wallet"} onClick={() => setTab("wallet")}>Кошелёк</button><button type="button" role="tab" aria-selected={tab === "points"} onClick={() => setTab("points")}>Общий счёт</button></div></div>
        {resource.loading ? <LoadingState /> : null}
        {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} /> : null}
        {resource.data ? <LedgerTable entries={resource.data[tab]} empty="Здесь появятся подтверждённые начисления и списания." /> : null}
      </section>
    </>
  );
}

export function ShopPage() {
  const { me, refresh } = useAuth();
  const [params] = useSearchParams();
  if (!me) return <LoadingState />;
  const orderId = params.get("order");
  return orderId !== null ? <OrderReceipt key={`${me.user.id}:${orderId}`} orderId={orderId} />
    : <BonusShop key={me.user.id} me={me} refresh={refresh} />;
}

export function RafflePage() {
  const { me, refresh } = useAuth();
  return me ? <MemberGiveaways key={me.user.id} userId={me.user.id}
    canParticipate={me.permissions.giveaways_member ?? me.permissions.member} refresh={refresh} /> : <LoadingState />;
}
