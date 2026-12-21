import { Disconnected, useFeatures } from "../features";
import { useState } from "react";
import { useAuth } from "../auth";
import { EmptyState, ErrorState, LoadingState, Metric, StatusMark, TableScroll } from "../components/ui";
import { useResource } from "../hooks";
import { formatDuration, formatNumber } from "../lib";
import { EvidenceForm } from "./OperationEvidence";
import { AdminControls, DraftEditor, MarathonEvidenceLinks, PrizeResults } from "./OperationAdmin";
import {
  discordMessage, operationHref, prizeLabels, prizeSlots, qualificationIssueMessages, stateLabels, timeLabel,
  type GatheringProgress, type Operation, type OperationDetail, type OperationsResponse, type QualificationIssue, type ResultRow,
} from "./operations-api";
import "./operations.css";

const refreshOptions = { pollIntervalMs: 15_000, clearOnNotFound: true };
const discordChannel = /^https:\/\/discord\.com\/channels\/[1-9]\d{16,19}\/[1-9]\d{16,19}$/;

function Phase({ state }: { state: Operation["state"] }) {
  return <StatusMark label={stateLabels[state]} tone={state === "active" ? "success"
    : state === "scheduled" || state === "ended" ? "warning" : "neutral"} />;
}

function DateRange({ operation }: { operation: Operation }) {
  return <><time dateTime={operation.starts_at}>{timeLabel(operation.starts_at)}</time>
    {" — "}<time dateTime={operation.ends_at}>{timeLabel(operation.ends_at)}</time></>;
}

export function OperationsPage() {
  return useFeatures().discord ? <ConnectedOperationsPage /> : <main id="main-content"><Disconnected service="account" /></main>;
}

function ConnectedOperationsPage() {
  const { status, me, error, refresh } = useAuth();
  const query = new URLSearchParams(location.search);
  const staff = query.get("staff") === "1";
  const heading = staff ? "Управление мероприятиями" : "Мероприятия GOD";
  const back = staff ? "/staff" : "/dashboard";
  const canOpen = staff ? me?.permissions.leadership || me?.permissions.superadmin
    : me?.permissions.gatherings_member ?? me?.permissions.member;

  return <div className="operations">
    <header className="operations-header">
      <a className="brand brand--compact" href={back} aria-label="В кабинет GOD Dynasty">
        <img src="/community.svg" alt="" width="40" height="40" />
        <span><strong>GOD</strong><small>Dynasty</small></span>
      </a>
      <a className="text-link" href={back}>{staff ? "Панель управления" : "Личный кабинет"}</a>
    </header>
    <main className="operations-main">
      <h1>{heading}</h1>
      {status === "loading" ? <LoadingState label="Проверяем сессию" /> : null}
      {status === "error" ? <ErrorState message={error || "Сервис авторизации недоступен."} onRetry={() => void refresh()} /> : null}
      {status === "anonymous" ? <EmptyState title="Вход в GOD Dynasty" action={<a className="button button--primary"
        href={`/oauth/start?${new URLSearchParams({ return_to: location.pathname + location.search })}`}>Войти через Discord</a>}>
        Доступ к мероприятиям проверяется по роли в Discord.
      </EmptyState> : null}
      {status === "authenticated" && me ? canOpen
        ? <OperationsWorkspace staff={staff} query={query} />
        : <ErrorState message={staff ? "Управление мероприятиями доступно руководству GOD." : "Для участия требуется роль семьи GOD."} /> : null}
    </main>
  </div>;
}

function OperationsWorkspace({ staff, query }: { staff: boolean; query: URLSearchParams }) {
  const root = `/api/${staff ? "staff" : "me"}/operations`;
  const list = useResource<OperationsResponse>(root, undefined, refreshOptions);
  const requested = query.get("event");
  const creating = staff && (query.get("new") === "1" || query.get("copy") === "1");
  const selection = list.data?.operations.find(operation => operation.id === requested)
    ?? (!creating && !requested ? list.data?.operations.find(operation => operation.state === "active") : undefined);
  const path = selection && !creating ? `${root}/${encodeURIComponent(selection.id)}` : null;
  const member = staff ? query.get("member") : null;
  const detailPath = path && member ? `${path}?${new URLSearchParams({ member })}` : path;
  const detail = useResource<OperationDetail>(detailPath, undefined, refreshOptions);

  if (list.error) return <ErrorState message={list.error} onRetry={() => void list.reload()} />;
  if (!list.data) return <LoadingState label="Загружаем мероприятия" />;
  if (requested && !selection) return <EmptyState title="Мероприятие недоступно"
    action={<a className="button button--secondary" href={operationHref(staff)}>Все мероприятия</a>}>
    Выберите мероприятие из списка.
  </EmptyState>;

  if (creating) return <section className="operation-panel" aria-labelledby="operation-draft-title">
    <a className="text-link" href={operationHref(true, selection?.id)}>Назад к мероприятиям</a>
    <h2 id="operation-draft-title">{selection ? "Копия мероприятия" : "Новое мероприятие"}</h2>
    <DraftEditor root={root} channels={list.data.voice_channels ?? []} preset={list.data.preset} copy={selection} />
  </section>;

  return <>
    <section className="operations-list" aria-label="Список мероприятий">
      {staff ? <a className="button button--primary" href={operationHref(true, undefined, "new")}>Создать мероприятие</a> : null}
      {list.data.operations.length ? <ul className="operation-links">
        {list.data.operations.map(operation => <li key={operation.id}>
          <a className="operation-link" href={operationHref(staff, operation.id)} aria-current={selection?.id === operation.id ? "page" : undefined}>
            <strong>{operation.title}</strong><Phase state={operation.state} />
            <small><DateRange operation={operation} /></small>
          </a>
        </li>)}
      </ul> : <EmptyState title="Мероприятий пока нет">
        {staff ? "Создайте черновик, выберите каналы и назначьте время." : "Здесь появится расписание и ваш результат."}
      </EmptyState>}
    </section>
    {detail.error ? <ErrorState message={detail.error} onRetry={() => void detail.reload()} /> : null}
    {detail.loading && !detail.data ? <LoadingState label="Открываем мероприятие" /> : null}
    {path && detail.data && !detail.error ? <OperationView key={detail.data.operation.id} detail={detail.data} staff={staff}
      url={path} member={member} channels={list.data.voice_channels ?? []} reload={async () => { await detail.reload(); await list.reload(); }} /> : null}
  </>;
}

function OperationView({ detail, staff, url, member, channels, reload }: {
  detail: OperationDetail; staff: boolean; url: string; member: string | null; channels: NonNullable<OperationsResponse["voice_channels"]>;
  reload: () => Promise<void>;
}) {
  const { operation, rows, me, winners } = detail;
  const [draftIsDirty, setDraftIsDirty] = useState(false);
  const total = prizeSlots.reduce((sum, slot) => sum + operation.prizes[slot], 0);
  const boxPoints = operation.box_loading_points_per_day ?? 0;
  const editable = staff && operation.state === "draft";
  const voiceLinks = (detail.voice_channels ?? []).filter(({ url }) => url && discordChannel.test(url));
  const marathonUrl = detail.marathon_url && discordChannel.test(detail.marathon_url) ? detail.marathon_url : undefined;
  const takesMarathonEvidence = operation.marathon_evidence_enabled === true;
  const marathonChannel = marathonUrl
    ? <a className="text-link" href={marathonUrl} target="_blank" rel="noopener noreferrer">канал «Марафон» в Discord</a>
    : "канал «Марафон» в Discord";

  return <div className="operation-detail">
    <section className="operation-panel operation-summary">
      <header className="operation-heading">
        <div><h2>{operation.title}</h2><p><DateRange operation={operation} /></p></div>
        <Phase state={operation.state} />
      </header>
      <div className="operation-summary-grid">
        <div>
          <h3>Баллы за время в войсе</h3>
          <p>1 балл за каждые {operation.voice_step_minutes} мин. До {operation.voice_max_points} баллов за мероприятие.</p>
          <p className="text-muted">Засчитывается подтверждённое ботом время в выбранных каналах.</p>
          {operation.state === "active" && voiceLinks.length ? <div className="operation-voice-links">
            {voiceLinks.map(channel => <a key={channel.id} className="button button--secondary" href={channel.url} target="_blank" rel="noopener noreferrer">
              {`Войти в «${channel.name}»`}
            </a>)}
          </div> : null}
        </div>
        <div>
          <h3>Призы{total > 0 ? ` · ${formatNumber(total)} игровых $` : ""}</h3>
          <ul className="operation-prizes">
            {prizeSlots.filter(slot => operation.prizes[slot] > 0).map(slot => <li key={slot}>
              <span>{prizeLabels[slot]}</span><strong>{formatNumber(operation.prizes[slot])} $</strong>
            </li>)}
          </ul>
          {total === 0 ? <p className="text-muted">Призы не заданы.</p> : null}
        </div>
      </div>
    </section>

    {editable ? <section className="operation-panel">
      <h2>Настройки черновика</h2><DraftEditor root="/api/staff/operations" current={operation} channels={channels}
        reload={reload} onDirty={setDraftIsDirty} />
    </section> : null}

    {staff ? <>
      <AdminControls detail={detail} url={url} reload={reload} draftIsDirty={draftIsDirty} />
      {boxPoints > 0 && operation.state === "active" ? <section className="operation-panel">
        <h2>Погрузка коробок</h2>
        <p>{boxPoints} баллов за день по МСК. После сбора отметьте пришедших и сохраните явку.</p>
        <a className="button button--secondary" href="/staff/gatherings/new?template=box_loading">Создать сбор «Погрузка коробок»</a>
      </section> : null}
      {operation.state !== "draft" ? <AttendanceReview detail={detail} member={member} /> : null}
      <UnlinkedCaptureReview detail={detail} />
    </> : <>
      <ProgressCard row={me} operation={operation} issues={detail.qualification_issues ?? []} />
      {detail.gathering_progress ? <section className="operation-panel">
        <h2>Мои сборы</h2>
        <p>Обычный сбор засчитывается за 5 подтверждённых минут в любом обычном войсе сервера GOD в первые 15 минут после начала.</p>
        <p>Кнопка «Буду» сохраняет ваш ответ. Баллы появятся, когда подтвердится явка.</p>
        <details className="operation-qualification">
          <summary>Как подтверждается явка</summary>
          <p>При переходе между войсами подтверждённое время суммируется. В карточке указан рекомендуемый канал встречи.</p>
          <p>Организатор также может подтвердить обычный сбор. Капты засчитываются по Static ID из официальных итогов Majestic, даже без войса.</p>
        </details>
        <GatheringProgressList rows={detail.gathering_progress} />
      </section> : null}
      <section className="operation-panel">
        <h2>Задания</h2>
        {takesMarathonEvidence ? <p>Фото и видео, отправленные в {marathonChannel} во время мероприятия, автоматически попадут на проверку.</p> : null}
        <ul className="operation-rules">
          <li><strong>Сбор</strong> · 10 баллов за подтверждённую явку, до трёх сборов.</li>
          {boxPoints > 0 ? <li><strong>Погрузка коробок</strong> · {boxPoints} баллов за день по МСК после подтверждения организатором.</li> : null}
          <li><strong>Команда в войсе</strong> · 5 баллов за вечер, до двух вечеров.</li>
          <li><strong>Дуэт</strong> · 10 баллов. Укажите Static ID напарника и опишите совместное задание.</li>
          <li><strong>Кадр</strong> · 10 баллов за скриншот или ссылку на клип с семьёй.</li>
          <li><strong>Маркет</strong> · 20 баллов после проверки.
            <ol className="operation-rules">
              <li>Откройте <a className="text-link" href="/marketplace">Маркет GOD</a>, выберите товар и сделайте скрин его карточки.</li>
              <li>Выложите скрин в {takesMarathonEvidence ? "тот же канал" : marathonChannel}. В том же сообщении напишите, купили бы вы товар, продали или подождали, и объясните почему. Например, «Я бы подождал, потому что последние сделки были дешевле».</li>
              {!takesMarathonEvidence ? <li>В меню сообщения выберите «Копировать ссылку на сообщение». {me?.ticket_id
                ? "Добавьте ссылку в своё обращение по операции."
                : "Вставьте ссылку в форму заданий по операции и нажмите «Отправить на проверку»."}</li> : null}
            </ol>
          </li>
          <li><strong>Сайт или бот</strong> · 20 баллов за полезное предложение или описание ошибки с шагами.</li>
        </ul>
        <p>Для общего зачёта нужен один подтверждённый сбор и подтверждённый разбор Маркета или предложение по сайту или боту.
          {boxPoints === 0 ? ` Максимум ${100 + operation.voice_max_points} баллов.` : ""} Зачёт отдельный от марафона.</p>
        {takesMarathonEvidence && operation.state === "active" ? <p>{me?.ticket_id
          ? "Другие задания можно добавить в своё обращение."
          : "Остальные задания можно отправить через форму ниже."}</p> : null}
        {me?.marathon_evidence_pending ? <StatusMark label="Материалы на проверке" tone="warning" /> : null}
        <MarathonEvidenceLinks posts={me?.marathon_posts} />
        {me?.ticket_id ? <a className="button button--secondary" href={`/dashboard/support/${encodeURIComponent(me.ticket_id)}`}>Открыть своё обращение</a>
          : operation.state === "active" ? <EvidenceForm operation={operation} reload={reload} /> : null}
      </section>
    </>}

    {operation.state !== "draft" ? <Leaderboard rows={rows} staff={staff} member={me} operationId={operation.id} /> : null}
    {winners?.length ? <PrizeResults winners={winners} canPay={staff && operation.state === "finalized"} url={url} reload={reload} /> : null}
  </div>;
}

const gatheringStatus = {
  confirmed: { label: "Засчитано", tone: "success" },
  pending: { label: "Ожидает подтверждения", tone: "warning" },
  not_confirmed: { label: "Явка не подтверждена", tone: "neutral" },
  limit_reached: { label: "Явка подтверждена · лимит", tone: "neutral" },
} as const;

const gatheringSource = { voice: "Журнал войса", capture: "Итоги Majestic", manual: "Отметка организатора" };

function GatheringProgressList({ rows, staff }: { rows: GatheringProgress[]; staff?: boolean }) {
  if (!rows.length) return <p className="text-muted">Сборы за это мероприятие пока не появились.</p>;
  return <ul className="operation-gathering-progress">
    {rows.map(row => <li key={row.id}>
      <div>
        <strong>{row.title}</strong>
        <small><time dateTime={row.starts_at}>{timeLabel(row.starts_at)}</time>
          {row.source ? ` · ${gatheringSource[row.source]}` : null}</small>
        {row.voice_url && discordChannel.test(row.voice_url) && row.status === "pending" && !staff
          ? <a className="text-link" href={row.voice_url}>{`Войти в рекомендуемый войс${row.voice_name ? ` «${row.voice_name}»` : ""}`}</a>
          : row.voice_name ? <small>Войс из объявления · {row.voice_name}</small> : null}
        {staff && row.gathering_id !== null ? <a className="text-link" href={`/staff/gatherings/${encodeURIComponent(row.gathering_id ?? row.id)}`}>Открыть сбор и сверить отметки</a>
          : row.discord_url && discordMessage.test(row.discord_url)
            ? <a className="text-link" href={row.discord_url}>{row.gathering_id === null ? "Итоги в Discord" : "Объявление в Discord"}</a> : null}
      </div>
      <StatusMark {...gatheringStatus[row.status]} />
      {row.points > 0 ? <strong>+{row.points} б.</strong> : null}
    </li>)}
  </ul>;
}

function AttendanceReview({ detail, member }: { detail: OperationDetail; member: string | null }) {
  const review = detail.attendance_review;
  return <section className="operation-panel" id="attendance">
    <h2>Проверить явку участника</h2>
    <form className="operation-actions" method="get" action="/operations.html#attendance">
      <input type="hidden" name="staff" value="1" />
      <input type="hidden" name="event" value={detail.operation.id} />
      <label>Discord ID <input name="member" defaultValue={member ?? ""} inputMode="numeric"
        pattern="[1-9][0-9]{16,18}" maxLength={19} required /></label>
      <button className="button button--secondary" type="submit">Показать сборы</button>
    </form>
    {review ? <>
      <p><strong>{review.participant.display_name ?? review.participant.user_id}</strong></p>
      <GatheringProgressList rows={review.gatherings} staff />
    </> : null}
  </section>;
}

function UnlinkedCaptureReview({ detail }: { detail: OperationDetail }) {
  const { me } = useAuth();
  const captures = detail.unlinked_capture_attendance;
  if (!captures?.length) return null;
  const canLink = me?.permissions.roles_verified && me.permissions.roster_link_primary;
  const canCredit = detail.operation.state === "active" || detail.operation.state === "ended";

  return <section className="operation-panel" aria-labelledby="unlinked-capture-attendance">
    <h2 id="unlinked-capture-attendance">Капты без подтверждённой привязки</h2>
    <p>Явка подтверждена официальными итогами Majestic. {canCredit
      ? "Баллы появятся после подтверждения привязки Discord в пределах лимита мероприятия."
      : "Итоги мероприятия уже зафиксированы."}</p>
    <ul className="operation-gathering-progress">
      {captures.map(capture => <li key={capture.match_id}>
        <div>
          <strong>Капт{capture.opponent ? ` · ${capture.opponent}` : ` #${capture.match_id}`}</strong>
          <small><time dateTime={capture.starts_at}>{timeLabel(capture.starts_at)}</time></small>
          {capture.discord_url && discordMessage.test(capture.discord_url)
            ? <a className="text-link" href={capture.discord_url}>Итоги в Discord</a> : null}
          <p>Static ID {capture.static_ids.map(staticId => <span key={staticId}>
            {canLink && /^[1-9]\d{0,8}$/.test(staticId) ? <a className="text-link"
              href={`/staff/roster?${new URLSearchParams({ static: staticId, discord: "unlinked" })}`}
              aria-label={`Открыть Static ID ${staticId} в составе`}>#{staticId}</a> : `#${staticId}`}{" "}
          </span>)}</p>
        </div>
      </li>)}
    </ul>
  </section>;
}

function ProgressCard({ operation, row, issues }: { operation: Operation; row?: ResultRow; issues: QualificationIssue[] }) {
  const perPoint = 60 * operation.voice_step_minutes;
  const next = perPoint - ((row?.voice_seconds ?? 0) % perPoint);
  const saturated = (row?.voice_points ?? 0) >= operation.voice_max_points;
  return <section className="operation-panel">
    <h2>Ваш результат</h2>
    <div className="operation-stats">
      <Metric label="Засчитано в войсе" value={formatDuration(row?.voice_seconds ?? 0)} />
      <Metric label="Баллы за войс" value={`${row?.voice_points ?? 0} / ${operation.voice_max_points}`} />
      <Metric label="Подтверждённые сборы" value={row?.gatherings ?? 0} />
      <Metric label="Баллы мероприятия" value={row?.score ?? 0} />
    </div>
    {(operation.box_loading_points_per_day ?? 0) > 0 ? <p>Погрузка коробок · {row?.box_loading_days ?? 0} дн. · {row?.box_loading_points ?? 0} б.</p> : null}
    {operation.state === "active" && operation.voice_max_points > 0 ? <>
      <progress className="operation-progress" max={operation.voice_max_points} value={row?.voice_points ?? 0} aria-label="Прогресс баллов за войс" />
      <p className="text-muted">{saturated ? "Лимит баллов за войс достигнут." : `До следующего балла за войс · ${formatDuration(next)}`}</p>
    </> : null}
    {row?.qualified ? <StatusMark label="Условия общего зачёта выполнены" tone="success" /> : null}
    {issues.length > 0 ? <details className="operation-qualification">
      <summary>Почему не засчиталось?</summary>
      <ul className="operation-rules">
        {issues.map(issue => <li key={issue}>{issue === "submission_missing" && operation.marathon_evidence_enabled === true
          && operation.state === "active" ? "Опубликуйте фото или видео в канале «Марафон» либо отправьте задание через форму мероприятия."
          : qualificationIssueMessages[issue]}</li>)}
      </ul>
    </details> : null}
  </section>;
}

function Leaderboard({ rows, staff, member, operationId }: { rows: ResultRow[]; staff: boolean; member?: ResultRow; operationId: string }) {
  let place = 0;
  return <section className="operation-panel">
    <h2>Таблица результатов</h2>
    {rows.length ? <TableScroll label="Таблица результатов мероприятия">
      <table className="operation-table">
        <thead><tr><th scope="col">Место</th><th scope="col">Участник</th><th scope="col">Время в войсе</th>
          <th scope="col">Сборы</th><th scope="col">Баллы</th><th scope="col">Зачёт</th></tr></thead>
        <tbody>{rows.map(row => <tr key={row.user_id}>
          <td>{row.qualified ? ++place : "—"}</td>
          <th scope="row">{staff ? <a className="text-link"
            href={`${operationHref(true, operationId)}&${new URLSearchParams({ member: row.user_id })}#attendance`}>
            {row.display_name || "Участник GOD"}</a> : row.display_name || "Участник GOD"}{row.user_id === member?.user_id ? " · Вы" : ""}</th>
          <td>{formatDuration(row.voice_seconds)}</td><td>{row.gatherings}</td><td><strong>{row.score}</strong></td>
          <td>{row.qualified ? "Да" : "Условия не выполнены"}</td>
        </tr>)}</tbody>
      </table>
    </TableScroll> : <p className="text-muted">{staff ? "Результаты появятся после первой зачтённой активности."
      : "Здесь будут участники, которые выполнили условия общего зачёта."}</p>}
  </section>;
}
