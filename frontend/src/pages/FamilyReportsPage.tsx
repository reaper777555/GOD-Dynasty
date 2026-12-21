import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { ApiError, apiRequest, jsonMutation } from "../api/client";
import { useAuth } from "../auth";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, TableScroll } from "../components/ui";
import { useMutationState, useResource } from "../hooks";
import { formatDate, formatDuration, formatNumber, getErrorMessage } from "../lib";
import "./family-reports.css";

interface RecruiterRow {
  user_id: string;
  display_name: string;
  claimed: number;
  invited: number;
  interviewed: number;
  accepted: number;
  rejected: number;
  last_accepted_at: string | null;
  current_recruiter: number;
}

const recruitmentPeriods = [
  { value: "7", label: "7 дней" },
  { value: "30", label: "30 дней" },
  { value: "90", label: "90 дней" },
] as const;

const recruitmentColumns = [
  { key: "claimed", label: "Взял в работу", summary: "Взято в работу" },
  { key: "invited", label: "Вызвал", summary: "Вызовы" },
  { key: "interviewed", label: "Провёл обзвон", summary: "Проведённые обзвоны" },
  { key: "accepted", label: "Принял", summary: "Принято" },
  { key: "rejected", label: "Завершил отказом", summary: "Отказы" },
] as const;

export function RecruitmentReportPage() {
  const [period, setPeriod] = useState<(typeof recruitmentPeriods)[number]["value"]>("30");
  return (
    <div className="recruitment-report">
      <PageTitle title="Работа рекрутеров" actions={
        <div className="recruitment-period" role="group" aria-label="Период отчёта">
          {recruitmentPeriods.map((option) => (
            <button key={option.value} type="button" aria-pressed={period === option.value}
              onClick={() => setPeriod(option.value)}>{option.label}</button>
          ))}
        </div>
      } />
      <RecruitmentReportTable key={period} period={period} />
    </div>
  );
}

function RecruitmentReportTable({ period }: { period: string }) {
  const report = useResource<{ rows: RecruiterRow[] }>(`/api/staff/recruitment-report?period=${period}`);
  const rows = report.data?.rows ?? [];
  if (report.loading) return <LoadingState />;
  if (report.error) return <ErrorState message={report.error} onRetry={() => void report.reload()} />;
  if (!rows.length) return <EmptyState title="Пока нет действий по заявкам">Здесь появятся принятые в работу заявки и решения за выбранный период.</EmptyState>;

  return (
    <>
      <section aria-labelledby="recruitment-recap-title">
        <h2 id="recruitment-recap-title">Действия за период</h2>
        <dl className="recruitment-recap">
          {recruitmentColumns.map(({ key, summary }) => (
            <div className={`recruitment-recap__item recruitment-recap__item--${key}`} key={key}>
              <dt>{summary}</dt>
              <dd>{formatNumber(rows.reduce((total, row) => total + row[key], 0))}</dd>
            </div>
          ))}
        </dl>
      </section>
      <section aria-labelledby="recruitment-details-title">
        <h2 id="recruitment-details-title">По рекрутерам</h2>
        <TableScroll label="Статистика работы рекрутеров">
          <table className="recruitment-table" role="table">
            <thead role="rowgroup">
              <tr role="row">
                <th scope="col">Участник</th>
                {recruitmentColumns.map(({ key, label }) => <th scope="col" key={key}>{label}</th>)}
                <th scope="col">Последний приём</th>
              </tr>
            </thead>
            <tbody role="rowgroup">
              {rows.map((row) => (
                <tr role="row" key={row.user_id}>
                  <td role="cell" className="recruitment-table__person">
                    {/^[1-9]\d{14,19}$/u.test(row.user_id)
                      ? <a href={`https://discord.com/users/${row.user_id}`} target="_blank" rel="noreferrer">{row.display_name || row.user_id}</a>
                      : <span>{row.display_name || row.user_id}</span>}
                    {row.current_recruiter ? <small>Рекрутер</small> : null}
                  </td>
                  {recruitmentColumns.map(({ key, label }) => (
                    <td role="cell" className="recruitment-table__count" key={key}>
                      <span className="recruitment-table__mobile-label" aria-hidden="true">{label}</span>
                      <strong>{formatNumber(row[key])}</strong>
                    </td>
                  ))}
                  <td role="cell" className="recruitment-table__last">
                    <span className="recruitment-table__mobile-label" aria-hidden="true">Последний приём</span>
                    {row.last_accepted_at
                      ? <time dateTime={row.last_accepted_at}>{formatDate(row.last_accepted_at, true)}</time>
                      : <span className="recruitment-table__no-date">Нет приёмов в журнале</span>}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </TableScroll>
      </section>
    </>
  );
}

interface ReportSettings {
  enabled: boolean;
  delivery_time: string;
  recipient_ids: string[];
  voice_idle_days: number;
  birthday_horizon_days: number;
  recruiter_idle_days: number;
}

const reportEndpoint = "/api/admin/family-reports";
const manualReportEndpoint = `${reportEndpoint}/manual`;
const manualReportPeriods = [
  { value: "today", label: "Сегодня" },
  { value: "yesterday", label: "Вчера" },
] as const;
type ManualReportPeriod = (typeof manualReportPeriods)[number]["value"];
const moscowReportDate = new Intl.DateTimeFormat("ru-RU", {
  day: "numeric", month: "long", year: "numeric", timeZone: "Europe/Moscow",
});
const moscowReportTime = new Intl.DateTimeFormat("ru-RU", {
  hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: "Europe/Moscow",
});

interface ManualDelivery {
  day: string;
  report_date?: string;
  revision?: string;
  retry_generation?: number;
  status: "ready" | "queued" | "sent" | "partial" | "unavailable" | "failed";
  total: number;
  sent: number;
  unavailable: number;
}

interface ReportPreview {
  report_date: string;
  observed_at?: string | null;
  voice_seconds: number | null;
  messages: number | null;
  active_members: number | null;
  member_count: number | null;
  accepted: number;
  recipient_count: number;
  scheduled_time: string;
  scheduled_enabled: boolean;
  manual_enabled: boolean;
}

interface ReportDeliveryState {
  delivery: ManualDelivery;
  scheduled_delivery?: ManualDelivery | null;
  manual_delivery?: ManualDelivery | null;
  updated_delivery?: ManualDelivery | null;
}

interface ManualReport extends ReportDeliveryState {
  preview: ReportPreview;
}

export function FamilyReportsPage() {
  const { me } = useAuth();
  const [searchParams] = useSearchParams();
  if (!me?.permissions.superadmin && !me?.permissions.leadership) {
    return <Notice tone="error">Сводка доступна руководству GOD Dynasty.</Notice>;
  }
  const dispatch = searchParams.get("dispatch");
  if (dispatch !== null) return <ScheduledReportDelivery key={dispatch} day={dispatch} />;
  return <DailyReportWorkspace canConfigure={Boolean(me.permissions.superadmin)} />;
}

function ScheduledReportDelivery({ day }: { day: string }) {
  const query = new URLSearchParams({ status: "1", day });
  const report = useResource<ReportDeliveryState>(`${manualReportEndpoint}?${query}`, undefined, { pollIntervalMs: 30_000 });
  const delivery = report.data?.scheduled_delivery;
  const reportDate = delivery?.report_date;
  return <section className="family-report-settings">
    <PageTitle title="Доставка сводки" actions={<Link to="/staff/reports?period=yesterday">К ежедневной сводке</Link>} />
    {report.loading && !report.data ? <LoadingState /> : null}
    {report.error ? <ErrorState message={report.error} onRetry={() => void report.reload()} /> : null}
    {report.data ? <section className="family-report-preview panel">
      {reportDate ? <h2>Сводка за <time dateTime={reportDate}>
        {moscowReportDate.format(new Date(`${reportDate}T12:00:00Z`))}
      </time></h2> : null}
      <dl className="family-report-preview__delivery-states">
        <ReportDeliveryStatus label="По расписанию" state={delivery} fallback="Доставка пока не подтверждена" />
        <RecruiterChannelDelivery day={day} />
      </dl>
    </section> : null}
  </section>;
}

function RecruiterChannelDelivery({ day }: { day: string }) {
  const { data, error, loading } = useResource<{
    delivery: { delivered_at: string; url: string; complete: boolean | null } | null;
  }>(`/api/staff/reports/recruiter-channel?${new URLSearchParams({ day })}`, undefined, { pollIntervalMs: 30_000 });
  const receipt = data?.delivery;
  return <div className="family-report-preview__delivery-row">
    <dt>Канал рекрутеров</dt>
    <dd>{receipt ? <>
      <a href={receipt.url} target="_blank" rel="noreferrer">Открыть пост в Discord</a>
      {" · "}<time dateTime={receipt.delivered_at}>{moscowReportDate.format(new Date(receipt.delivered_at))}
        {" · "}{new Intl.DateTimeFormat("ru-RU", { timeStyle: "short", timeZone: "Europe/Moscow" })
          .format(new Date(receipt.delivered_at))} МСК</time>
      {receipt.complete === false ? " · Опубликованы подтверждённые данные" : null}
    </> : error ? "Не удалось проверить доставку" : loading ? "Проверяем доставку…" : "Доставка пока не подтверждена"}</dd>
  </div>;
}

function DailyReportWorkspace({ canConfigure }: { canConfigure: boolean }) {
  const configuration = useResource<{ settings: ReportSettings }>(canConfigure ? reportEndpoint : null);
  const [searchParams, setSearchParams] = useSearchParams();
  const period = searchParams.get("period") === "yesterday" ? "yesterday" : "today";
  const report = useResource<ManualReport>(period === "today" ? `${manualReportEndpoint}?period=today` : manualReportEndpoint);
  const [dirty, setDirty] = useState(false);
  const [dateNotice, setDateNotice] = useState<string | null>(null);
  const reloadReport = report.reload;
  const refreshReport = useCallback(async (notice?: string) => {
    setDateNotice(notice ?? null);
    await reloadReport();
  }, [reloadReport]);

  async function refresh() {
    setDirty(false);
    await Promise.all([configuration.reload(), report.reload()]);
  }

  return (
    <section className="family-report-settings">
      <PageTitle title="Ежедневная сводка" actions={
        <div className="recruitment-period" role="group" aria-label="День сводки">
          {manualReportPeriods.map((option) => (
            <button key={option.value} type="button" aria-pressed={period === option.value}
              onClick={() => {
                setDateNotice(null);
                const next = new URLSearchParams(searchParams);
                if (option.value === "yesterday") next.set("period", option.value);
                else next.delete("period");
                setSearchParams(next, { replace: true });
              }}>{option.label}</button>
          ))}
        </div>
      } />
      {dateNotice ? <Notice tone="warning">{dateNotice}</Notice> : null}
      {report.loading && !report.data ? <LoadingState /> : null}
      {report.error ? <ErrorState message={report.error} onRetry={() => void report.reload()} /> : null}
      {report.data ? <ManualDeliveryPanel key={`${period}:${report.data.preview.report_date}`} report={report.data} period={period} dirty={dirty}
        waiting={report.loading || Boolean(report.error) || (canConfigure && (configuration.loading || Boolean(configuration.error)))}
        onDateChange={refreshReport} /> : null}
      {configuration.loading && !configuration.data ? <LoadingState /> : null}
      {configuration.error ? <ErrorState message={configuration.error} onRetry={() => void configuration.reload()} /> : null}
      {configuration.data ? <FamilyReportSettingsForm settings={configuration.data.settings}
        onDirtyChange={setDirty} onSaved={refresh} /> : null}
    </section>
  );
}

const deliveryLabels: Record<ManualDelivery["status"], string> = {
  ready: "Отправки ещё не было",
  queued: "В очереди",
  sent: "Доставлено",
  partial: "Доставлено частично",
  unavailable: "Личные сообщения недоступны",
  failed: "Доставка не удалась",
};

const retryableDelivery = new Set<ManualDelivery["status"]>(["partial", "unavailable", "failed"]);
type DeliveryAction = "send" | "retry" | "resend";

function ReportDeliveryStatus({ label, state, fallback }: { label: string; state?: ManualDelivery | null; fallback: string }) {
  return <div className="family-report-preview__delivery-row">
    <dt>{label}</dt>
    <dd className="family-report-preview__status" role="status">
      {state ? <>
        <strong>{deliveryLabels[state.status]}</strong>
        {state.status !== "ready" ? <> · {state.sent} из {state.total}</> : null}
        {state.unavailable > 0 ? ` · ЛС недоступны: ${state.unavailable}` : ""}
      </> : fallback}
    </dd>
  </div>;
}

function ManualDeliveryPanel({ report, period, dirty, waiting, onDateChange }: {
  report: ManualReport; period: ManualReportPeriod; dirty: boolean; waiting: boolean; onDateChange: (notice?: string) => Promise<void>;
}) {
  const [observed, setObserved] = useState<{ report: ManualReport; state: ReportDeliveryState } | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const [accessError, setAccessError] = useState<string | null>(null);
  const [confirmation, setConfirmation] = useState<{ action: DeliveryAction; revision: string } | null>(null);
  const inFlight = useRef(false);
  const writeGeneration = useRef(0);
  const manual = useMutationState();
  const { preview } = report;
  const state = observed?.report === report ? observed.state : report;
  const delivery = state.delivery;
  const scheduled = state.scheduled_delivery;
  const updated = delivery.revision?.startsWith("resend-") ?? false;
  const manualCopy = state.manual_delivery === undefined ? (updated ? null : delivery) : state.manual_delivery;
  const updatedCopy = state.updated_delivery === undefined ? (updated ? delivery : null) : state.updated_delivery;
  const canRetry = retryableDelivery.has(delivery.status) && delivery.total > delivery.sent;
  const action: DeliveryAction = canRetry ? "retry" : delivery.status === "sent" ? "resend" : "send";
  const revision = delivery.revision ?? "manual";
  const separateCopy = action === "send" && Boolean(scheduled && (scheduled.sent > 0 || scheduled.status === "queued"));
  const confirming = confirmation?.action === action && confirmation.revision === revision;
  const disabled = dirty || waiting || manual.pending || !preview.manual_enabled
    || (canRetry ? delivery.total === 0 : preview.recipient_count === 0)
    || !(delivery.status === "ready" || delivery.status === "sent" || canRetry);
  const queued = delivery.status === "queued" || scheduled?.status === "queued";
  const waitingForSchedule = period === "yesterday" && preview.scheduled_enabled
    && (scheduled === null || scheduled?.status === "ready");
  const refreshDelay = queued ? 6000 : waitingForSchedule ? 30000 : null;

  useEffect(() => {
    if (refreshDelay === null) return;
    const controller = new AbortController();
    let timer: number;
    const schedule = () => { timer = window.setTimeout(() => void checkStatus(), refreshDelay); };
    async function checkStatus() {
      const generation = writeGeneration.current;
      try {
        const query = new URLSearchParams({ status: "1", day: delivery.day });
        if (period === "today") query.set("period", period);
        const refreshed = await apiRequest<ReportDeliveryState>(
          `${manualReportEndpoint}?${query}`,
          { cache: "no-store", signal: AbortSignal.any([controller.signal, AbortSignal.timeout(16000)]) },
        );
        if (!controller.signal.aborted) {
          if (inFlight.current || generation !== writeGeneration.current) {
            schedule();
            return;
          }
          if (!refreshed?.delivery || (refreshed.delivery.report_date && refreshed.delivery.report_date !== preview.report_date)) {
            throw new Error("Сервер ещё не подтвердил статус выбранной сводки.");
          }
          setStatusError(null);
          setObserved({ report, state: refreshed });
          if (refreshed.delivery.status === "queued" || refreshed.scheduled_delivery?.status === "queued"
            || (period === "yesterday" && preview.scheduled_enabled
              && (refreshed.scheduled_delivery === null || refreshed.scheduled_delivery?.status === "ready"))) schedule();
        }
      } catch (error) {
        if (controller.signal.aborted) return;
        if (error instanceof ApiError) {
          if (error.status === 401 || error.status === 403) {
            setAccessError(getErrorMessage(error));
            return;
          }
          if (error.status === 400 || error.status === 409) {
            setObserved(null);
            void onDateChange();
            return;
          }
        }
        setStatusError("Статус доставки пока недоступен. Проверка повторится автоматически.");
        schedule();
      }
    }
    schedule();
    return () => { window.clearTimeout(timer); controller.abort(); };
  }, [delivery.day, onDateChange, period, preview.report_date, preview.scheduled_enabled, refreshDelay, report]);

  async function send(requested: DeliveryAction) {
    if (inFlight.current || disabled || requested !== action || ((requested === "resend" || separateCopy) && !confirming)) return;
    inFlight.current = true;
    writeGeneration.current++;
    try {
      const dateSelection = { period, report_date: preview.report_date };
      const payload = requested === "retry" ? { ...dateSelection, retry: true, expected_revision: revision, retry_generation: delivery.retry_generation ?? 0 }
        : requested === "resend" ? { ...dateSelection, resend: true, expected_revision: revision } : dateSelection;
      const result = await manual.run(async () => {
        try {
          const response = await apiRequest<{ delivery: ManualDelivery }>(manualReportEndpoint, {
            method: "POST", body: JSON.stringify(payload), signal: AbortSignal.timeout(18000),
          });
          if (!response?.delivery || !Object.hasOwn(deliveryLabels, response.delivery.status)) {
            throw new Error("Сайт пока не подтвердил постановку в очередь. Проверьте статус перед повтором.");
          }
          return response;
        } catch (error) {
          if (error instanceof ApiError && error.status === 409) {
            setConfirmation(null);
            setObserved(null);
            await onDateChange(getErrorMessage(error));
            return null;
          }
          throw error;
        }
      }, "");
      if (result) {
        setConfirmation(null);
        if (result.delivery.report_date && result.delivery.report_date !== preview.report_date) {
          await onDateChange();
          return;
        }
        if (result.delivery.revision?.startsWith("resend-") || requested === "resend") {
          setObserved({ report, state: { ...state, delivery: result.delivery, manual_delivery: manualCopy, updated_delivery: result.delivery } });
        } else {
          setObserved({ report, state: { ...state, delivery: result.delivery, manual_delivery: result.delivery } });
        }
      }
    } finally {
      inFlight.current = false;
      writeGeneration.current++;
    }
  }

  if (accessError) return <Notice tone="error">{accessError}</Notice>;
  const observedAt = preview.observed_at ? new Date(preview.observed_at) : null;
  const observedTime = observedAt && Number.isFinite(observedAt.getTime()) ? moscowReportTime.format(observedAt) : null;
  const metrics = [
    { label: "Время в голосе", value: preview.voice_seconds === null ? "—" : formatDuration(preview.voice_seconds) },
    { label: "Учтённые сообщения", value: preview.messages === null ? "—" : formatNumber(preview.messages) },
    { label: "Активные участники", value: preview.active_members === null ? "—" : `${formatNumber(preview.active_members)} из ${formatNumber(preview.member_count ?? 0)}` },
    { label: "Принятые заявки", value: formatNumber(preview.accepted) },
  ];
  return (
    <section className="family-report-preview panel" aria-labelledby="report-preview-title">
      <div className="family-report-preview__header">
        <div>
          <h2 id="report-preview-title">Сводка за <time dateTime={preview.report_date}>{moscowReportDate.format(new Date(`${preview.report_date}T12:00:00Z`))}</time></h2>
          {period === "today"
            ? <p>{observedTime ? <>С начала дня до <time dateTime={preview.observed_at ?? undefined}>{observedTime} МСК</time></>
              : "С начала дня по МСК"}</p>
            : <p>Итоги дня по МСК</p>}
        </div>
        {period === "yesterday" ? <p className="family-report-preview__schedule">{preview.scheduled_enabled
          ? `Автоотправка в ${preview.scheduled_time} МСК` : "По расписанию выключена"}</p> : null}
      </div>
      <dl className="family-report-preview__metrics">
        {metrics.map(({ label, value }) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
      </dl>
      <p className="family-report-preview__details">Время в голосе складывается по участникам семьи. Активные участники — те, у кого есть учтённое сообщение или время в голосе.</p>
      <p className="family-report-preview__details">В Discord также придут топ по голосу, работа рекрутеров и ближайшие дни рождения.</p>
      {preview.member_count === null ? <p className="family-report-preview__details">На сайте пока нет данных о составе для подсчёта активности.</p> : null}
      <div className="family-report-preview__delivery">
        <div>
          <strong>Личные сообщения Discord</strong>
          <p>{formatNumber(preview.recipient_count)} в списке рассылки</p>
        </div>
        {confirming ? (
          <div className="form-actions" role="group" aria-label="Повторная отправка" aria-describedby="report-resend-hint">
            <Button type="button" variant="secondary" disabled={manual.pending} onClick={() => setConfirmation(null)}>Отмена</Button>
            <Button type="button" disabled={disabled} onClick={() => void send(action)}>
              {manual.pending ? "Ставим в очередь…" : "Подтвердить отправку"}
            </Button>
          </div>
        ) : (
          <Button type="button" disabled={disabled} onClick={() => {
            if (action === "resend" || separateCopy) setConfirmation({ action, revision });
            else void send(action);
          }}>
            {manual.pending ? "Ставим в очередь…" : action === "retry" ? "Повторить недоставленным"
              : action === "resend" ? "Отправить повторно" : separateCopy ? "Отправить отдельную копию" : "Отправить сейчас"}
          </Button>
        )}
      </div>
      {confirming ? <p id="report-resend-hint" className="family-report-preview__details">
        {separateCopy ? "Ручная отправка создаст отдельную копию, включая получателей авторассылки." : "Получатели получат ещё одну копию сводки."}
      </p> : null}
      {canRetry ? <p className="family-report-preview__details">Повтор получат только те, кому эта копия ещё не доставлена.</p> : null}
      {dirty ? <p className="family-report-preview__details">Сохраните изменения, чтобы отправить сводку.</p> : null}
      {!preview.manual_enabled ? <p className="family-report-preview__details">Отправка недоступна в безопасном режиме.</p> : null}
      <dl className="family-report-preview__delivery-states">
        {period === "yesterday" ? <ReportDeliveryStatus label="По расписанию" state={scheduled}
          fallback={preview.scheduled_enabled ? "Доставка пока не подтверждена" : "Рассылка выключена"} /> : null}
        {period === "yesterday" ? <RecruiterChannelDelivery day={delivery.day} /> : null}
        <ReportDeliveryStatus label="Вручную" state={manualCopy} fallback="Отправки ещё не было" />
        {updatedCopy || state.updated_delivery !== undefined ? <ReportDeliveryStatus label="Обновлённая копия" state={updatedCopy}
          fallback="Копию ещё не отправляли" /> : null}
      </dl>
      {statusError ? <p role="status">{statusError}</p> : null}
      {manual.error ? <Notice tone="error">
        {manual.error} <Button type="button" variant="quiet" onClick={() => void onDateChange()}>Обновить статус</Button>
      </Notice> : null}
    </section>
  );
}

function FamilyReportSettingsForm({ settings, onDirtyChange, onSaved }: {
  settings: ReportSettings; onDirtyChange: (dirty: boolean) => void; onSaved: () => Promise<void>;
}) {
  const mutation = useMutationState();

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const formElement = event.currentTarget;
    const form = new FormData(formElement);
    const recipientText = String(form.get("recipients") || "");
    const recipientIds = recipientText.split(/[\s,;]+/u).filter(Boolean);
    const saved = await mutation.run(() => jsonMutation<{ settings: ReportSettings }>(reportEndpoint, "PUT", {
      enabled: form.get("enabled") === "on",
      delivery_time: String(form.get("time") || ""),
      recipient_ids: recipientIds,
      voice_idle_days: Number(form.get("idle")),
      birthday_horizon_days: Number(form.get("birthdays")),
      recruiter_idle_days: Number(form.get("recruiterIdle")),
    }), "Настройки сводки сохранены.");
    if (saved) {
      const field = formElement.elements.namedItem("recipients");
      if (field instanceof HTMLTextAreaElement && field.value === recipientText) {
        field.value = saved.settings.recipient_ids.join("\n");
      }
      await onSaved();
    }
  }

  return (
    <form className="family-report-form" onChange={() => onDirtyChange(true)} onSubmit={(event) => void submit(event)}>
        <h2 className="family-report-form__title">Настройки рассылки</h2>
        <fieldset className="family-report-form__sections" disabled={mutation.pending}>
          <section className="panel stack-form" aria-labelledby="report-delivery">
            <h2 id="report-delivery">Личные сообщения Discord</h2>
            <label className="check-field"><input type="checkbox" name="enabled" defaultChecked={settings.enabled} /><span>Отправлять сводку ежедневно</span></label>
            <label><span>Время отправки, МСК</span><input name="time" type="time" required defaultValue={settings.delivery_time} /></label>
            <label><span>Discord ID получателей</span><textarea name="recipients" rows={3} maxLength={440} aria-describedby="report-recipients-help" defaultValue={settings.recipient_ids.join("\n")} /></label>
            <small id="report-recipients-help">Один ID на строку. Получатель должен состоять на сервере.</small>
          </section>
          <section className="panel stack-form" aria-labelledby="report-periods">
            <h2 id="report-periods">Периоды отчёта</h2>
            <label><span>Отсутствие в голосе, дней</span><input name="idle" type="number" min={1} max={90} required defaultValue={settings.voice_idle_days} /></label>
            <label><span>Без приёма у рекрутера, дней</span><input name="recruiterIdle" type="number" min={1} max={90} required defaultValue={settings.recruiter_idle_days ?? 14} /></label>
            <label><span>Ближайшие дни рождения, дней</span><input name="birthdays" type="number" min={1} max={60} required defaultValue={settings.birthday_horizon_days} /></label>
          </section>
        </fieldset>
        {mutation.error ? <Notice tone="error">{mutation.error}</Notice> : null}
        {mutation.message ? <Notice tone="success">{mutation.message}</Notice> : null}
        <Button type="submit" disabled={mutation.pending}>{mutation.pending ? "Сохраняем…" : "Сохранить"}</Button>
    </form>
  );
}
