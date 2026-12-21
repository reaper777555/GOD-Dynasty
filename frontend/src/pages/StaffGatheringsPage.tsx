import { useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { getErrorMessage } from "../lib";
import { LeaveMarker, type LeaveMarkerData } from "./LeaveMarker";
import "./staff-gatherings.css";

const pagePath = "/staff/gatherings";
const apiPath = "/api/staff/gatherings";
const gatheringIdPattern = /^[a-f0-9]{32}$/;
const snowflakePattern = /^[1-9]\d{16,19}$/;
const attendanceLabels = { unmarked: "Не отмечен", attended: "Пришёл", absent: "Не пришёл" } as const;
const rsvpLabels = { going: "Буду", late: "Опоздаю", declined: "Не смогу" } as const;
const templateLabels = {
  capture: "Капт", bank: "Банк", drop: "Дроп", meeting: "Общий сбор",
  box_loading: "Погрузка коробок", custom: "Свой шаблон",
} as const;
type Attendance = keyof typeof attendanceLabels;
type Rsvp = keyof typeof rsvpLabels;
type Template = keyof typeof templateLabels;
type GatheringAction = "save" | "reopen" | "update";
type SourceStatus = "ready" | "stale" | "awaiting_capture" | "unavailable";
type Marks = Record<string, Attendance>;

interface Counts {
  online: number;
  attended: number;
  absent: number;
  unmarked: number;
}

interface ChannelOption { id: string; name: string }
interface ChannelOptions {
  voice_channels: ChannelOption[];
  text_channels: ChannelOption[];
  observed_at: string | null;
}

interface Schedule {
  title: string;
  template_key?: Template | null;
  starts_at?: string | null;
  location?: string | null;
  group_id?: string | null;
  voice_channel_id?: string | null;
  reminder_minutes?: number[];
}

interface Publication {
  status: "not_requested" | "queued" | "published" | "failed";
  channel_id: string | null;
  message_id: string | null;
  url?: string | null;
}

const reminderLabels = {
  scheduled: { label: "Запланировано", tone: "neutral" },
  awaiting_publication: { label: "Ждёт публикации", tone: "neutral" },
  pending: { label: "Ожидает отправки", tone: "neutral" },
  sent: { label: "Отправлено", tone: "success" },
  expired_unconfirmed: { label: "Срок прошёл, отправка не подтверждена", tone: "warning" },
  closed: { label: "Сбор завершён", tone: "neutral" },
} as const;

interface GatheringReminder {
  offset_minutes: number;
  due_at: string | null;
  deadline_at: string | null;
  state: keyof typeof reminderLabels;
  sent_at: string | null;
  discord_message_id: string | null;
  discord_channel_id: string | null;
}

interface GatheringSummary extends Schedule {
  id: string;
  status: "active" | "saved";
  phase?: GatheringPhase;
  version: number;
  created_at: string;
  saved_at: string | null;
  counts: Counts;
  auto_capture?: boolean;
  capture_attendance?: { confirmed_count: number | null } | null;
  group_tag?: string | null;
  publication?: Publication;
  rsvp_counts?: Record<Rsvp, number> | null;
}

interface Participant {
  leave?: LeaveMarkerData;
  static_id: string;
  name: string;
  rank: string | null;
  online: boolean | null;
  attendance: Attendance;
  discord_user_id: string | null;
  attendance_version?: number;
  attendance_actor_name?: string | null;
  attendance_updated_at?: string | null;
  voice_state?: "in_channel" | "outside" | "unknown";
  voice_observed_at?: string | null;
  rsvp?: Rsvp | null;
  characters?: { static_id: string; name: string; is_secondary: boolean }[];
}

interface Gathering extends GatheringSummary {
  capture_attendance?: { confirmed_count: number | null; players?: CapturePlayer[] } | null;
  observed_at: string | null;
  source_status: SourceStatus;
  participants: Participant[];
  voice_channel_url?: string | null;
  guild_id?: string;
  reminders?: GatheringReminder[];
  capture_progress?: CaptureProgress | null;
}

interface CapturePlayer {
  static_id: string;
  name: string | null;
}

interface CaptureProgress {
  received_at: string | null;
  processed_at: string;
  pings: { number: number; state: "sent" | "pending" | "unconfirmed"; sent_at?: string; retry_at?: string | null; url?: string }[];
  result: { match_id: number; observed_at: string; linked_at: string } | null;
}

interface CaptureResult {
  match_id: number;
  opponent: string;
  played_at: string;
  outcome: "win" | "loss" | null;
  direction: "attack" | "defense" | null;
  discord_url: string | null;
}

const moscowTime = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow",
});
const byName = new Intl.Collator("ru", { sensitivity: "base", numeric: true });
const filters = {
  exempt: "Освобождены от сбора",
  all: "Все участники", online: "В игре", voice: "В нужном войсе", ...attendanceLabels,
} as const;
type AttendanceFilter = keyof typeof filters;
const observationRefresh = { pollIntervalMs: 15_000 };

function Time({ value }: { value: string | null }) {
  if (!value) return null;
  const parsed = new Date(value);
  return Number.isFinite(parsed.getTime()) ? <time dateTime={value}>{moscowTime.format(parsed)} МСК</time> : null;
}

function externalDiscordUrl(value: string | null | undefined): string | undefined {
  return value && /^https:\/\/discord\.com\/channels\/[1-9]\d{16,19}\/[1-9]\d{16,19}(?:\/[1-9]\d{16,19})?$/.test(value)
    ? value : undefined;
}

type GatheringPhase = "active" | "upcoming" | "saved" | "awaiting_result" | "needs_close";

function gatheringPhase(gathering: GatheringSummary): GatheringPhase {
  if (gathering.status === "saved") return "saved";
  return gathering.phase ?? (gathering.starts_at && Date.parse(gathering.starts_at) > Date.now() ? "upcoming" : "active");
}

const phaseLabels: Record<GatheringPhase, string> = {
  active: "Идёт сейчас", upcoming: "Запланирован", saved: "Завершён",
  awaiting_result: "Ожидаем итог Majestic", needs_close: "Нужно завершить",
};

function CaptureAttendance({ gathering }: { gathering: GatheringSummary }) {
  const attendance = gathering.capture_attendance;
  if (attendance?.confirmed_count != null) return <div><strong>{attendance.confirmed_count}</strong> пришли по Majestic</div>;
  if (attendance) return <div>Итоги получены. Подтверждённые Static ID пока недоступны.</div>;
  return <div>{gatheringPhase(gathering) === "upcoming" ? "Явка появится после итогов Majestic" : "Ждём официальные итоги Majestic"}</div>;
}

function gatheringSearchNeedle(search: string) {
  return search.trim().toLocaleLowerCase("ru-RU").replace(/^#/, "");
}

function matchesGatheringSearch({ static_id, name }: CapturePlayer, needle: string) {
  return !needle || static_id.includes(needle) || name?.toLocaleLowerCase("ru-RU").includes(needle);
}

function CaptureAttendancePlayers({ players }: { players: CapturePlayer[] }) {
  const [search, setSearch] = useState("");
  const needle = gatheringSearchNeedle(search);
  const shown = players.filter(player => matchesGatheringSearch(player, needle))
    .sort((left, right) => byName.compare(left.name ?? left.static_id, right.name ?? right.static_id)
      || byName.compare(left.static_id, right.static_id));

  return <section className="gathering-panel gathering-overview gathering-people" aria-label="Явка по итогам Majestic">
    <h2>Явка по итогам Majestic</h2>
    <label className="gathering-field">Поиск по итогам
      <input type="search" placeholder="Ник или Static ID" value={search} onChange={event => setSearch(event.target.value)} />
    </label>
    {shown.length ? <ul className="gathering-members gathering-capture-players">
      {shown.map(player => <li key={player.static_id}>
        <div className="gathering-member__identity">
          {player.name ? <><strong><bdi>{player.name}</bdi></strong><small>#{player.static_id}</small></>
            : <strong>#{player.static_id}</strong>}
        </div>
        <StatusMark label="Присутствовал по Majestic" tone="success" />
      </li>)}
    </ul> : <EmptyState title="Игроки не найдены">Проверьте ник или Static ID.</EmptyState>}
  </section>;
}

function useGatheringWrite() {
  const retry = useRef<{ request: string; key: string } | null>(null);
  const sending = useRef(false);
  const [pending, setPending] = useState(false);
  async function write(path: string, method: "POST" | "PUT", fields: unknown) {
    if (sending.current) return null;
    const body = JSON.stringify(fields);
    const request = JSON.stringify([method, path, body]);
    if (retry.current?.request !== request) retry.current = { request, key: crypto.randomUUID() };
    sending.current = true;
    setPending(true);
    try {
      const result = await apiRequest<{ gathering: Gathering }>(path, {
        method, body, headers: { "Idempotency-Key": retry.current.key },
      });
      retry.current = null;
      return result.gathering;
    } finally {
      sending.current = false;
      setPending(false);
    }
  }
  return { write, pending };
}

function BackToGatherings() {
  return <Link className="gathering-back" to={pagePath}><Icon name="arrow" width="16" height="16" />Все сборы</Link>;
}

function GatheringArchive() {
  const [offsets, setOffsets] = useState([0]);
  const offset = offsets.at(-1) ?? 0;
  const list = useResource<{ gatherings: GatheringSummary[]; next_offset: number | null }>(
    apiPath + (offset ? "?offset=" + offset : ""), undefined, { pollIntervalMs: 25_000 },
  );
  const rows = list.data?.gatherings ?? [];
  const upcoming = rows.filter(row => gatheringPhase(row) === "upcoming")
    .sort((left, right) => Date.parse(left.starts_at!) - Date.parse(right.starts_at!));
  const active = rows.filter(row => gatheringPhase(row) === "active");
  const toReview = rows.filter(row => ["awaiting_result", "needs_close"].includes(gatheringPhase(row)));
  const saved = rows.filter(row => gatheringPhase(row) === "saved");

  function renderList(items: GatheringSummary[]) {
    return <ul className="gathering-archive">{items.map(gathering => {
      const phase = gatheringPhase(gathering);
      return <li key={gathering.id}>
        <Link to={pagePath + "/" + gathering.id} className="gathering-archive__entry">
          <div className="gathering-archive__title">
            <strong>{gathering.title}</strong>
            <small><Time value={gathering.starts_at || gathering.saved_at || gathering.created_at} /></small>
            {gathering.location ? <span>{gathering.location}</span> : null}
            {gathering.reminder_minutes?.length ? <span>Настроены напоминания @FQ за {gathering.reminder_minutes.join(", ")} мин</span> : null}
          </div>
          <div className="gathering-archive__counts">
            {gathering.template_key === "capture" ? <CaptureAttendance gathering={gathering} /> : <>
              <span><strong>{gathering.counts.attended}</strong> пришли</span>
              <span><strong>{gathering.counts.absent}</strong> отсутствуют</span>
              <span><strong>{gathering.counts.unmarked}</strong> ждут отметки</span>
            </>}
          </div>
          <StatusMark label={phaseLabels[phase]} tone={phase === "active" ? "success" : "neutral"} />
          <Icon name="arrow" width="18" height="18" />
        </Link>
      </li>;
    })}</ul>;
  }

  return <section className="gatherings-page">
    <PageTitle title="Сборы" actions={<Link className="button button--primary" to={pagePath + "/new"}>Открыть сбор</Link>} />
    {list.error && !list.data ? <ErrorState message={list.error} onRetry={() => void list.reload()} />
      : !list.data && list.loading ? <LoadingState label="Загружаем сборы" />
        : !rows.length && offset === 0 ? <EmptyState title="Сборов пока нет">Откройте первый сбор, чтобы отметить участников.</EmptyState>
          : null}
    {active.length ? <section className="gathering-panel gathering-list" aria-label="Идут сейчас">
      <h2>Идут сейчас</h2>{renderList(active)}
    </section> : null}
    {upcoming.length ? <section className="gathering-panel gathering-list" aria-label="Предстоящие сборы">
      <h2>Предстоящие</h2>{renderList(upcoming)}
    </section> : null}
    {toReview.length ? <section className="gathering-panel gathering-list" aria-label="Незавершённые сборы">
      <h2>Незавершённые</h2>{renderList(toReview)}
    </section> : null}
    {saved.length || list.data && (list.data.next_offset !== null || offset > 0) ? <section className="gathering-panel gathering-list" aria-label="История сборов">
      <h2>Архив</h2>
      {renderList(saved)}
      {list.data && (list.data.next_offset !== null || offset > 0) ? <div className="gathering-pagination">
        <span>Страница {offsets.length}</span>
        <Button type="button" variant="secondary" disabled={!offset}
          onClick={() => setOffsets(previous => previous.slice(0, -1))}>Назад</Button>
        <Button type="button" variant="secondary" disabled={list.data.next_offset === null} onClick={() => {
          const next = list.data?.next_offset;
          if (next != null) setOffsets(previous => [...previous, next]);
        }}>Далее</Button>
      </div> : null}
    </section> : null}
  </section>;
}

interface ScheduleDraft {
  title: string;
  template: Template;
  starts: string;
  location: string;
  group: string;
  voice: string;
  reminders: string;
}

const moscowFields = new Intl.DateTimeFormat("en-GB", {
  year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
  timeZone: "Europe/Moscow", hourCycle: "h23",
});

const quickStarts = [
  [0, "Сейчас"], [3, "Через 3 мин"], [5, "Через 5 мин"], [10, "Через 10 мин"],
] as const;
const reminderDeliveryWindowMs = 55_000; // Matches the Discord reminder scheduler's delivery window.

function moscowInput(date: Date): string {
  if (!Number.isFinite(date.getTime())) return "";
  const parts = Object.fromEntries(moscowFields.formatToParts(date).map(part => [part.type, part.value]));
  return `${parts.year}-${parts.month}-${parts.day}T${parts.hour}:${parts.minute}`;
}

function scheduleDraft(source?: Schedule): ScheduleDraft {
  return {
    title: source?.title ?? "",
    template: source?.template_key ?? "custom",
    starts: moscowInput(new Date(source?.starts_at ?? "")),
    location: source?.location ?? "",
    group: source?.group_id ?? "",
    voice: source?.voice_channel_id ?? "",
    reminders: source?.reminder_minutes?.join(", ") ?? "",
  };
}

function parseReminderMinutes(value: string): number[] {
  const writtenMinutes = value.trim();
  if (!writtenMinutes) return [];
  if (!/^\d{1,3}(?:\s*,\s*\d{1,3}|\s+\d{1,3})*$/.test(writtenMinutes)) {
    throw new Error("Укажите минуты до начала через запятую или пробел.");
  }
  const minutes = [...new Set(writtenMinutes.split(/[,\s]+/).map(Number))].sort((left, right) => right - left);
  if (minutes.length > 5 || minutes.some(value => value < 1 || value > 180)) {
    throw new Error("Укажите до пяти разных напоминаний от 1 до 180 минут.");
  }
  return minutes;
}

function scheduleStart(starts: string, existingStart?: string | null): string | null {
  if (!starts) return null;
  if (existingStart && starts === moscowInput(new Date(existingStart))) return existingStart;
  return new Date(`${starts}:00+03:00`).toISOString();
}

function scheduleValue(draft: ScheduleDraft, existingStart?: string | null): Required<Schedule> {
  const reminderMinutes = parseReminderMinutes(draft.reminders);
  if (draft.template === "box_loading" && !draft.starts) throw new Error("Укажите дату и время погрузки коробок.");
  if (reminderMinutes.length && !draft.starts) throw new Error("Укажите время начала для напоминаний @FQ.");
  return {
    title: draft.title.trim(),
    template_key: draft.template,
    starts_at: scheduleStart(draft.starts, existingStart),
    location: draft.location.trim() || null,
    group_id: draft.group || null,
    voice_channel_id: draft.voice || null,
    reminder_minutes: reminderMinutes,
  };
}

function ReminderPreview({ value, existingStart, reminders }: {
  value: ScheduleDraft;
  existingStart?: string | null;
  reminders?: GatheringReminder[];
}) {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 5_000);
    return () => window.clearInterval(timer);
  }, []);

  let minutes: number[];
  let start: number;
  try {
    minutes = parseReminderMinutes(value.reminders);
    start = Date.parse(scheduleStart(value.starts, existingStart) ?? "");
  } catch {
    return null;
  }
  if (!Number.isFinite(start) || !minutes.length) return null;

  const alreadySent: number[] = [];
  const expired: number[] = [];
  const due: number[] = [];
  const upcoming: number[] = [];
  for (const offset of minutes) {
    const dueAt = start - offset * 60_000;
    const deadline = Math.min(start, dueAt + reminderDeliveryWindowMs);
    if (reminders?.some(reminder => reminder.offset_minutes === offset && reminder.state === "sent")) alreadySent.push(offset);
    else if (now >= deadline) expired.push(offset);
    else if (now >= dueAt) due.push(offset);
    else upcoming.push(offset);
  }
  const preview = [
    expired.length ? `Срок прошёл для ${expired.join(", ")} мин.` : null,
    due.length ? `Уже подошло время напоминания за ${due.join(", ")} мин.` : null,
    upcoming.length ? `По расписанию за ${upcoming.join(", ")} мин.` : null,
    alreadySent.length ? `Уже отправлено за ${alreadySent.join(", ")} мин.` : null,
  ];
  return <>{preview.filter(Boolean).join(" ")}</>;
}

function ScheduleFields({ value, onChange, channels, pending, focus, quickStart, existingStart, reminders, autoCapture }: {
  autoCapture?: boolean;
  value: ScheduleDraft;
  onChange: (value: ScheduleDraft) => void;
  channels: ChannelOptions | null | undefined;
  pending: boolean;
  focus?: boolean;
  quickStart?: boolean;
  existingStart?: string | null;
  reminders?: GatheringReminder[];
}) {
  const voices = channels?.voice_channels ?? [];
  return <fieldset className="gathering-schedule-fields" disabled={pending}>
    <label className="gathering-field">Название сбора
      <input autoFocus={focus} value={value.title} maxLength={120} required placeholder="Например, вечерний сбор"
        onChange={event => onChange({ ...value, title: event.target.value })} />
    </label>
    {!autoCapture && <label className="gathering-field">Шаблон
      <select value={value.template} onChange={event => {
        const template = event.target.value as Template;
        const title = value.title && value.title !== templateLabels[value.template] ? value.title
          : template === "custom" ? "" : templateLabels[template];
        onChange({ ...value, template, title });
      }}>
        {Object.entries(templateLabels).map(([key, label]) => <option value={key} key={key}>{label}</option>)}
      </select>
    </label>}
    <label className="gathering-field">Дата и время, МСК
      <input type="datetime-local" value={value.starts} required={autoCapture || value.template === "box_loading"}
        onChange={event => onChange({ ...value, starts: event.target.value })} />
    </label>
    <label className="gathering-field">Голосовой канал
      <select value={value.voice} onChange={event => onChange({ ...value, voice: event.target.value })}>
        <option value="">Без голосового канала</option>
        {value.voice && !voices.some(channel => channel.id === value.voice)
          ? <option value={value.voice}>Текущий голосовой канал</option> : null}
        {voices.map(channel => <option value={channel.id} key={channel.id}>{channel.name}</option>)}
      </select>
    </label>
    {quickStart ? <div className="gathering-quick-start" role="group" aria-label="Быстрое время начала">
      {quickStarts.map(([minutes, label]) => <Button key={minutes} type="button" variant="secondary"
        onClick={() => onChange({ ...value, starts: moscowInput(new Date(Date.now() + minutes * 60_000)) })}>
        {label}
      </Button>)}
    </div> : null}
    <label className="gathering-field">Точка встречи
      <input value={value.location} maxLength={180} placeholder="Например, у семейного склада"
        onChange={event => onChange({ ...value, location: event.target.value })} />
    </label>
    <label className="gathering-field">groupID
      <input value={value.group} autoCapitalize="characters" spellCheck={false} maxLength={32}
        pattern="[A-Z0-9]{1,12}" placeholder="Например, 2DCE6" title="До 12 латинских букв или цифр"
        onChange={event => onChange({ ...value, group: event.target.value.trim().replace(/^groupid\s*:\s*/i, "").toUpperCase() })} />
    </label>
    <div className="gathering-field gathering-reminder-field">
      <label htmlFor="gathering-reminder-minutes">Напоминания @FQ, минут до начала</label>
      <input id="gathering-reminder-minutes" aria-describedby="gathering-reminder-hint gathering-reminder-preview"
        value={value.reminders} maxLength={42} autoComplete="off" placeholder="Например, 10, 5, 2"
        onChange={event => onChange({ ...value, reminders: event.target.value })} />
      <small id="gathering-reminder-hint">До пяти напоминаний после публикации карточки. Пустое поле — только первый пинг.</small>
      <small id="gathering-reminder-preview" aria-live="polite" hidden={!value.starts || !value.reminders.trim()}>
        {value.starts && value.reminders.trim() ? <ReminderPreview value={value} existingStart={existingStart} reminders={reminders} /> : null}
      </small>
    </div>
  </fieldset>;
}

function NewGathering() {
  const navigate = useNavigate();
  const [query] = useSearchParams();
  const { refresh } = useAuth();
  const [schedule, setSchedule] = useState<ScheduleDraft>(() => {
    const draft = scheduleDraft();
    return query.get("template") === "box_loading"
      ? { ...draft, title: templateLabels.box_loading, template: "box_loading" }
      : draft;
  });
  const [created, setCreated] = useState<Gathering | null>(null);
  const [publish, setPublish] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const channels = useResource<ChannelOptions>(apiPath + "/channels");
  const { write, pending } = useGatheringWrite();
  const destination = channels.data?.text_channels?.[0];
  const checkingDestination = channels.loading && !channels.data;

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (checkingDestination || !schedule.title.trim()) return;
    setError(null);
    try {
      const details = scheduleValue(schedule);
      const modern = schedule.template !== "custom" || details.starts_at || details.location || details.group_id
        || details.voice_channel_id || details.reminder_minutes.length;
      const gathering = created ?? await write(apiPath, "POST", modern ? details : { title: details.title });
      if (!gathering) return;
      setCreated(gathering);
      if (publish && destination) {
        await write(apiPath + "/" + gathering.id + "/publish", "POST", { version: gathering.version });
      }
      navigate(pagePath + "/" + gathering.id, { replace: true });
    } catch (failure) {
      setError(getErrorMessage(failure));
      if (failure instanceof ApiError && (failure.status === 401 || failure.status === 403)) void refresh();
    }
  }

  return <section className="gatherings-page gathering-new">
    <BackToGatherings />
    <PageTitle title="Новый сбор" />
    <form className="gathering-panel gathering-new__form" onSubmit={create}>
      <ScheduleFields value={schedule} onChange={setSchedule} channels={channels.data} pending={pending || Boolean(created)} focus quickStart />
      {destination ? <label className="check-field">
        <input type="checkbox" checked={publish} disabled={pending} onChange={event => setPublish(event.target.checked)} />
        <span>Опубликовать в #{destination.name}
          {publish ? <small className="gathering-publication-note">
            Публикация упомянет @FQ. Изменения обновят ту же карточку.
          </small> : null}
        </span>
      </label> : checkingDestination ? <small role="status" className="gathering-publication-note">Проверяем канал Discord…</small>
        : <Notice tone="warning">Канал объявлений недоступен. Публикацию можно запустить позже из карточки сбора.</Notice>}
      {error ? <Notice tone="error">{error}</Notice> : null}
      <div className="gathering-actions">
        <Button type="submit" disabled={checkingDestination || pending || !schedule.title.trim()}>{pending ? "Открываем…"
          : publish && destination ? created ? "Повторить публикацию" : "Создать и опубликовать" : "Открыть без объявления"}</Button>
        <Link className="button button--secondary" to={created ? pagePath + "/" + created.id : pagePath}>
          {created ? "Перейти к сбору" : "Отмена"}
        </Link>
      </div>
    </form>
  </section>;
}

function SourceBadge({ gathering }: { gathering: Gathering }) {
  const saved = gathering.status === "saved";
  const ready = gathering.source_status === "ready";
  return <div className="gathering-source">
    <div>
      <strong>{saved ? "Онлайн на момент сохранения" : "Онлайн в Majestic"}</strong>
      {gathering.observed_at ? <Time value={gathering.observed_at} /> : <small>Подтверждённого снимка пока нет</small>}
    </div>
    <StatusMark label={saved ? (ready ? "Зафиксирован" : "Не подтверждён")
      : ready ? "Данные актуальны" : gathering.source_status === "stale" ? "Данные устарели" : "Данные недоступны"}
      tone={ready ? "success" : "warning"} />
  </div>;
}

function Presence({ state }: { state: boolean | null }) {
  if (state === null) return <span className="gathering-presence">Неизвестно</span>;
  return <StatusMark label={state ? "В игре" : "Вне игры"} tone={state ? "success" : "neutral"} />;
}

function ParticipantRow({ member, mark, autoCapture, editable, pending, onMark, onCopy }: {
  member: Participant;
  mark: Attendance;
  autoCapture: boolean;
  editable: boolean;
  pending: boolean;
  onMark: (status: Attendance) => void;
  onCopy: (member: Participant) => void;
}) {
  const hasDiscord = member.discord_user_id !== null && snowflakePattern.test(member.discord_user_id);
  const twins = member.characters?.filter(character => character.is_secondary) ?? [];
  return <li className="gathering-member">
    <div className="gathering-member__identity">
      <strong><bdi>{member.name}</bdi></strong>
      <LeaveMarker value={member.leave} context="row" />
      <small>#{member.static_id}{member.rank ? <> · <bdi>{member.rank}</bdi></> : null}</small>
      {twins.length ? <small title={twins.map(character => character.name).join(", ")}>Твинки · {twins.length}</small> : null}
    </div>
    <div className="gathering-member__presence">
      <span className="gathering-mobile-label">Majestic</span><Presence state={member.online} />
    </div>
    <div className="gathering-member__voice">
      <span className="gathering-mobile-label">Войс</span>
      {member.voice_state === "in_channel" ? <StatusMark label="В войсе" tone="success" />
        : <span className="gathering-presence">{member.voice_state === "outside" ? "Вне войса" : "—"}</span>}
    </div>
    {!autoCapture ? <>
      <div className="gathering-member__rsvp">
        <span className="gathering-mobile-label">Ответ</span>
        {member.rsvp ? <StatusMark label={rsvpLabels[member.rsvp]}
          tone={member.rsvp === "going" ? "success" : member.rsvp === "late" ? "warning" : "neutral"} />
          : <span className="gathering-presence">—</span>}
      </div>
      <div className="gathering-member__attendance">
        {editable ? <div role="group" className="gathering-marks" aria-label={"Посещаемость " + member.name}>
          <button type="button" className="gathering-mark" data-mark="attended" aria-pressed={mark === "attended"}
            disabled={pending} onClick={() => onMark("attended")}>{attendanceLabels.attended}</button>
          <button type="button" className="gathering-mark" data-mark="absent" aria-pressed={mark === "absent"}
            hidden={member.leave?.exempt} disabled={pending || member.leave?.exempt} onClick={() => onMark("absent")}>{attendanceLabels.absent}</button>
          {member.leave?.exempt && <span className="gathering-voluntary">По желанию</span>}
          <button type="button" className="gathering-mark gathering-mark--clear"
            aria-label={"Снять отметку у " + member.name} disabled={pending || mark === "unmarked"}
            onClick={() => onMark("unmarked")}><Icon name="close" width="17" height="17" /></button>
        </div> : member.leave?.exempt && mark !== "attended" ? <StatusMark label="Освобождён" tone="neutral" />
          : <StatusMark label={attendanceLabels[mark]} tone={mark === "attended" ? "success" : mark === "absent" ? "danger" : "neutral"} />}
      </div>
    </> : null}
    <div className="gathering-member__discord">
      {hasDiscord ? <Button type="button" variant="quiet" aria-label={"Скопировать упоминание Discord для " + member.name}
        onClick={() => onCopy(member)} title="Копировать упоминание Discord">@</Button>
        : <small title="Discord не привязан" aria-label="Discord не привязан">—</small>}
    </div>
  </li>;
}

type Draft = { version: number; marks: Marks; markVersions: Record<string, number> };
type MarkConflict = {
  static_id: string; attendance: Attendance; attendance_version?: number;
  attendance_actor_name?: string | null; attendance_updated_at?: string | null;
};

function attendanceConflicts(error: unknown): MarkConflict[] {
  if (!(error instanceof ApiError) || !Array.isArray(error.payload?.conflicts)) return [];
  return error.payload.conflicts.filter((row): row is MarkConflict => row && typeof row === "object"
    && typeof row.static_id === "string" && Object.hasOwn(attendanceLabels, row.attendance));
}

function applyMarks(
  previous: Draft | null, marks: Marks, participants: Participant[], version: number,
): Draft | null {
  const updated: Draft = {
    version: previous?.version ?? version,
    marks: { ...previous?.marks },
    markVersions: { ...previous?.markVersions },
  };
  for (const row of participants) {
    const mark = marks[row.static_id];
    if (!mark) continue;
    if (mark === row.attendance) {
      delete updated.marks[row.static_id];
      delete updated.markVersions[row.static_id];
    } else {
      updated.marks[row.static_id] = mark;
      if (typeof row.attendance_version === "number" && !Object.hasOwn(updated.markVersions, row.static_id)) {
        updated.markVersions[row.static_id] = row.attendance_version;
      }
    }
  }
  return Object.keys(updated.marks).length ? updated : null;
}

function readDraft(key: string): Draft | null {
  try {
    const raw = sessionStorage.getItem(key);
    if (!raw) return null;
    const stored = JSON.parse(raw) as { draft: Draft; savedAt: number };
    if (Date.now() - stored.savedAt > 6 * 3600 * 1000 || !Number.isInteger(stored.draft.version)) return null;
    if (!Object.entries(stored.draft.marks).every(([id, value]) => /^\d{1,12}$/.test(id) && Object.hasOwn(attendanceLabels, value))) return null;
    if (!Object.entries(stored.draft.markVersions).every(([id, version]) => Object.hasOwn(stored.draft.marks, id)
      && Number.isSafeInteger(version) && version >= 0)) return null;
    return stored.draft;
  } catch {
    return null;
  }
}

interface GatheringChange {
  version: number;
  action: "create" | GatheringAction;
  actor_name: string | null;
  created_at: string;
  detail: {
    changes?: Record<string, { from: Attendance; to: Attendance }>;
    schedule?: {
      group_id?: { from: string | null; to: string | null };
      reminder_minutes?: { from: number[] | null; to: number[] | null };
      [key: string]: unknown;
    };
    publication?: string;
  };
}

function GatheringHistory({ gathering }: { gathering: Gathering }) {
  const [offset, setOffset] = useState(0);
  const resource = useResource<{ history: GatheringChange[]; next_offset: number | null }>(
    `${apiPath}/${gathering.id}/history?offset=${offset}`,
  );
  const records = resource.data?.history ?? [];
  const byStatic = new Map(gathering.participants.map(row => [row.static_id, row.name]));
  const actions = { create: "Сбор открыт", save: "Сбор завершён", reopen: "Сбор открыт снова", update: "Отметки изменены" };
  return <section className="gathering-panel gathering-history" aria-label="История изменений">
    <h2>История изменений</h2>
    {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} />
      : resource.loading && !resource.data ? <LoadingState label="Загружаем историю" />
        : !records.length ? <p>Изменений пока нет.</p> : <ol>
          {records.map(record => <li key={record.version}>
            <div className="gathering-history__heading">
              <strong>{record.detail.publication ? "Объявление поставлено в очередь"
                : Object.keys(record.detail.schedule ?? {}).length ? "Параметры сбора изменены" : actions[record.action]}</strong>
              <Time value={record.created_at} />
            </div>
            <small>{record.actor_name || "Организатор"}</small>
            {record.detail.schedule?.group_id ? <p>
              groupID · {record.detail.schedule.group_id.from || "—"} → {record.detail.schedule.group_id.to || "—"}
            </p> : null}
            {record.detail.schedule?.reminder_minutes ? <p>
              Напоминания @FQ, мин · {record.detail.schedule.reminder_minutes.from?.join(", ") || "—"} → {record.detail.schedule.reminder_minutes.to?.join(", ") || "—"}
            </p> : null}
            {Object.entries(record.detail.changes ?? {}).map(([id, change]) => <p key={id}>
              {byStatic.get(id) ?? `Персонаж #${id}`} · {attendanceLabels[change.from]} → {attendanceLabels[change.to]}
            </p>)}
          </li>)}
        </ol>}
    {offset > 0 || resource.data?.next_offset != null ? <div className="gathering-actions">
      <Button type="button" variant="secondary" disabled={!offset} onClick={() => setOffset(value => Math.max(0, value - 30))}>Назад</Button>
      <Button type="button" variant="secondary" disabled={resource.data?.next_offset == null} onClick={() => {
        if (resource.data?.next_offset != null) setOffset(resource.data.next_offset);
      }}>Более ранние изменения</Button>
    </div> : null}
  </section>;
}

function GatheringWorkspace({ server, reload }: { server: Gathering; reload: () => Promise<void> }) {
  const { me, refresh } = useAuth();
  const [local, setLocal] = useState<Gathering | null>(null);
  const gathering = local && local.version > server.version ? local : server;
  const autoCapture = gathering.auto_capture === true;
  const { write, pending } = useGatheringWrite();
  const draftKey = `god-gathering-draft-v1:${me?.user.id ?? ""}:${gathering.id}`;
  const [draft, setDraft] = useState<Draft | null>(() => autoCapture ? null : readDraft(draftKey));
  const [correcting, setCorrecting] = useState(false);
  const manualAttendancePanel = useRef<HTMLDetailsElement>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState("");
  const [conflicts, setConflicts] = useState<MarkConflict[]>([]);
  const [needsRebase, setNeedsRebase] = useState(false);
  const [retries, setRetries] = useState(0);
  const [savePaused, setSavePaused] = useState(false);
  const [editingSchedule, setEditingSchedule] = useState<ScheduleDraft | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const [confirmFinish, setConfirmFinish] = useState(false);
  const [copyFallback, setCopyFallback] = useState("");
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<AttendanceFilter>("all");
  const channels = useResource<ChannelOptions>(apiPath + "/channels");
  const saved = gathering.status === "saved";
  const changed = Boolean(draft && Object.keys(draft.marks).length);
  const tracksRows = Boolean(changed && draft && Object.keys(draft.marks).every(id => Object.hasOwn(draft.markVersions, id)));
  const currentConflicts = tracksRows ? gathering.participants.filter(row =>
    draft && Object.hasOwn(draft.marks, row.static_id) && draft.marks[row.static_id] !== row.attendance &&
    row.attendance_version !== draft.markVersions[row.static_id],
  ) : [];
  const visibleConflicts = conflicts.length ? conflicts : currentConflicts;
  const staleDraft = changed && (needsRebase || (tracksRows ? visibleConflicts.length > 0 : draft?.version !== gathering.version));
  const editable = !autoCapture && (!saved || correcting);
  const isCapture = gathering.template_key === "capture";
  const PeoplePanel = isCapture ? "details" : "section";
  const officialPlayers = gathering.capture_attendance?.players;
  const sourceKnown = gathering.source_status === "ready";
  const needle = gatheringSearchNeedle(search);
  const participants = gathering.participants.map(member => ({
    ...member, attendance: draft?.marks[member.static_id] ?? member.attendance,
  })).sort((left, right) => Number(right.online === true) - Number(left.online === true) || byName.compare(left.name, right.name));
  const counts = {
    online: participants.filter(member => member.online === true).length,
    voice: participants.filter(member => member.voice_state === "in_channel").length,
    attended: participants.filter(member => member.attendance === "attended").length,
    absent: participants.filter(member => !member.leave?.exempt && member.attendance === "absent").length,
    unmarked: participants.filter(member => !member.leave?.exempt && member.attendance === "unmarked").length,
    exempt: participants.filter(member => member.leave?.exempt).length,
  };
  const shown = participants.filter(member => (matchesGatheringSearch(member, needle) ||
    member.characters?.some(character => matchesGatheringSearch(character, needle))) &&
    (filter === "all" || (filter === "online" ? member.online === true
      : filter === "voice" ? member.voice_state === "in_channel" : filter === "exempt" ? member.leave?.exempt
      : (!member.leave?.exempt || filter === "attended") && member.attendance === filter)));

  useEffect(() => {
    if (correcting && manualAttendancePanel.current) manualAttendancePanel.current.open = true;
  }, [correcting, isCapture]);
  const voiceSuggestions = participants.filter(member => !member.leave?.exempt && member.voice_state === "in_channel" && member.attendance === "unmarked");
  const publicationUrl = externalDiscordUrl(gathering.publication?.url);
  const guildId = publicationUrl?.split("/")[4] ?? gathering.guild_id;
  const voiceUrl = externalDiscordUrl(gathering.voice_channel_url);
  const voiceName = channels.data?.voice_channels?.find(channel => channel.id === gathering.voice_channel_id)?.name;
  const phase = gatheringPhase(gathering);
  const publication = gathering.publication;

  useEffect(() => {
    try {
      if (draft) sessionStorage.setItem(draftKey, JSON.stringify({ draft, savedAt: Date.now() }));
      else sessionStorage.removeItem(draftKey);
    } catch { /* The server can still save even if browser storage is unavailable. */ }
  }, [draft, draftKey]);

  function onMark(member: Participant, mark: Attendance) {
    if (staleDraft || pending) return;
    markRows({ [member.static_id]: mark });
  }

  function markRows(marks: Marks) {
    setDraft(previous => applyMarks(previous, marks, gathering.participants, gathering.version));
    setMessage("");
    setError(null);
    setSavePaused(false);
    setRetries(0);
  }

  async function submit(action: GatheringAction, automatic = false) {
    if (pending || staleDraft) return;
    setError(null);
    setMessage("");
    const marks = tracksRows ? Object.fromEntries(Object.entries(draft?.marks ?? {}).filter(([id, mark]) =>
      gathering.participants.find(row => row.static_id === id)?.attendance !== mark,
    )) : draft?.marks ?? {};
    if (automatic && Object.keys(marks).length === 0) {
      setDraft(null);
      setMessage("Отметки сохранены.");
      return;
    }
    const markVersions = tracksRows && draft
      ? Object.fromEntries(Object.keys(marks).map(id => [id, draft.markVersions[id]])) : undefined;
    try {
      const result = await write(apiPath + "/" + gathering.id, "PUT", {
        version: tracksRows && action === "update" && draft ? draft.version : gathering.version, action, marks,
        ...(markVersions && Object.keys(markVersions).length ? { mark_versions: markVersions } : {}),
      });
      if (!result) return;
      setLocal(result);
      setDraft(null);
      setCorrecting(false);
      setConflicts([]);
      setNeedsRebase(false);
      setRetries(0);
      setSavePaused(false);
      setMessage(action === "save" ? "Сбор сохранён в истории."
        : action === "reopen" ? "Сбор снова открыт." : "Отметки сохранены.");
      void reload();
    } catch (failure) {
      setError(getErrorMessage(failure));
      const temporary = failure instanceof ApiError ? failure.status === 429 || failure.status >= 500 : failure instanceof TypeError;
      if (automatic && temporary) setRetries(value => Math.min(value + 1, 5));
      else setSavePaused(true);
      if (failure instanceof ApiError && failure.status === 409) {
        const rows = attendanceConflicts(failure);
        setConflicts(rows);
        if (!rows.length) setNeedsRebase(true);
        await reload();
      }
      if (failure instanceof ApiError && (failure.status === 401 || failure.status === 403)) void refresh();
    }
  }

  useEffect(() => {
    if (!tracksRows || !changed || saved || pending || staleDraft || savePaused) return;
    const timer = window.setTimeout(() => void submit("update", true), retries
      ? Math.min(1500 * 2 ** (retries - 1), 20_000) : 650);
    return () => window.clearTimeout(timer);
  }, [changed, pending, retries, savePaused, saved, staleDraft, submit, tracksRows]);

  async function updateSchedule(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!editingSchedule || pending) return;
    setError(null);
    try {
      const result = await write(apiPath + "/" + gathering.id, "PUT", {
        version: gathering.version, action: "update", marks: {}, schedule: scheduleValue(editingSchedule, gathering.starts_at),
      });
      if (!result) return;
      setLocal(result);
      setEditingSchedule(null);
      setMessage("Параметры сбора сохранены.");
      void reload();
    } catch (failure) {
      setError(getErrorMessage(failure));
      if (failure instanceof ApiError && failure.status === 409) await reload();
    }
  }

  async function publishGathering() {
    setError(null);
    try {
      const result = await write(apiPath + "/" + gathering.id + "/publish", "POST", { version: gathering.version });
      if (!result) return;
      setLocal(result);
      setMessage("Публикация передана боту.");
      void reload();
    } catch (failure) {
      setError(getErrorMessage(failure));
      if (failure instanceof ApiError && failure.status === 409) await reload();
    }
  }

  function resolveConflicts(useOwn: boolean) {
    setDraft(previous => {
      if (!previous) return null;
      if (!visibleConflicts.length) {
        return useOwn ? { ...previous, version: gathering.version } : null;
      }
      const marks = { ...previous.marks };
      const markVersions = { ...previous.markVersions };
      for (const row of visibleConflicts) {
        if (!useOwn || marks[row.static_id] === row.attendance) {
          delete marks[row.static_id];
          delete markVersions[row.static_id];
        } else if (typeof row.attendance_version === "number") markVersions[row.static_id] = row.attendance_version;
      }
      return Object.keys(marks).length ? { version: gathering.version, marks, markVersions } : null;
    });
    if (useOwn && saved) setCorrecting(true);
    setConflicts([]);
    setNeedsRebase(false);
    setSavePaused(false);
    setRetries(0);
    setError(null);
  }

  async function copyMention(member: Participant) {
    if (!member.discord_user_id || !snowflakePattern.test(member.discord_user_id)) return;
    const mention = "<@" + member.discord_user_id + ">";
    try {
      await navigator.clipboard.writeText(mention);
      setCopyFallback("");
      setMessage("Упоминание " + member.name + " скопировано.");
    } catch {
      setCopyFallback(mention);
      setMessage("");
    }
  }

  function finish() {
    if (!autoCapture && publication && counts.unmarked && !confirmFinish) setConfirmFinish(true);
    else void submit("save");
  }

  return <section className="gatherings-page">
    <BackToGatherings />
    <PageTitle title={gathering.title} actions={<StatusMark label={phaseLabels[phase]} tone={phase === "active" ? "success" : "neutral"} />} />
    <section className="gathering-panel gathering-overview" aria-label="Итоги сбора">
      <div className="gathering-brief">
        <dl>
          {gathering.starts_at ? <div><dt>Начало</dt><dd><Time value={gathering.starts_at} /></dd></div> : null}
          {gathering.location ? <div><dt>Точка встречи</dt><dd>{gathering.location}</dd></div> : null}
          {gathering.group_id ? <div><dt>groupID</dt><dd><code>{gathering.group_id}</code></dd></div> : null}
          {gathering.group_tag ? <div><dt>Тег группы</dt><dd><code>{gathering.group_tag}</code></dd></div> : null}
          {gathering.reminders?.length ? <div><dt>Напоминания @FQ</dt>
            {gathering.reminders.map(reminder => {
              const status = reminderLabels[reminder.state];
              const messageUrl = reminder.state === "sent" && externalDiscordUrl(
                `https://discord.com/channels/${guildId}/${reminder.discord_channel_id}/${reminder.discord_message_id}`,
              );
              return <dd key={reminder.offset_minutes} className="gathering-actions">
                <span>За {reminder.offset_minutes} мин</span>
                <StatusMark {...status} />
                <Time value={reminder.state === "sent" ? reminder.sent_at : reminder.due_at} />
                {messageUrl ? <a href={messageUrl} target="_blank" rel="noreferrer">Открыть в Discord</a> : null}
              </dd>;
            })}
          </div> : gathering.reminder_minutes?.length ? <div><dt>Настроены напоминания @FQ</dt>
            <dd>{gathering.reminder_minutes.join(", ")} мин до начала</dd>
          </div> : null}
          {gathering.voice_channel_id ? <div><dt>Голосовой канал</dt><dd>
            {!autoCapture && voiceUrl ? <a href={voiceUrl} target="_blank" rel="noreferrer">{voiceName || "Открыть войс"}</a>
              : voiceName || "Голосовой канал выбран"}
          </dd></div> : null}
        </dl>
        <div className="gathering-actions">
          {publicationUrl ? <a href={publicationUrl} className="button button--secondary" target="_blank" rel="noreferrer">
            Карточка Discord
          </a> : null}
          {!saved && publication && publication.status !== "published" && publication.status !== "queued" ? <Button
            type="button" variant="secondary" disabled={pending || !channels.data?.text_channels?.length}
            onClick={() => void publishGathering()}>{publication.status === "failed" ? "Повторить публикацию" : "Опубликовать в Discord"}</Button> : null}
          {!saved && publication ? <Button type="button" variant="quiet" disabled={pending}
            onClick={() => {
              setError(null);
              setEditingSchedule(editingSchedule ? null : scheduleDraft(gathering));
            }}>Параметры сбора</Button> : null}
          {phase === "needs_close" ? <>
            <Button type="button" disabled={pending || staleDraft} onClick={finish}>
              {confirmFinish ? "Подтвердить завершение" : "Закрыть сбор и убрать из активных"}
            </Button>
            {confirmFinish ? <Button type="button" variant="quiet" onClick={() => setConfirmFinish(false)}>Отмена</Button> : null}
          </> : null}
          {publication ? <Button type="button" variant="quiet" aria-expanded={showHistory}
            onClick={() => setShowHistory(value => !value)}>История правок</Button> : null}
        </div>
      </div>
      {phase === "needs_close" ? <Notice tone="info">
        Сбор уже скрыт с главной участников.{!autoCapture && " При закрытии отметки сохранятся в архиве."}
      </Notice> : null}
      {phase === "needs_close" && confirmFinish ? <Notice tone="warning">
        Участников без отметки: {counts.unmarked}. Их статус сохранится.
      </Notice> : null}
      {publication?.status === "queued" ? <Notice tone="warning">Бот обрабатывает объявление. Статус обновится здесь.</Notice> : null}
      {publication?.status === "failed" ? <Notice tone="error">Объявление требует повторной публикации.</Notice> : null}
      {editingSchedule ? <form className="gathering-edit" onSubmit={updateSchedule}>
        <ScheduleFields value={editingSchedule} onChange={setEditingSchedule} channels={channels.data} pending={pending}
          autoCapture={autoCapture} existingStart={gathering.starts_at} reminders={gathering.reminders} />
        {publicationUrl ? <small className="gathering-publication-note">Изменения обновят опубликованную карточку в Discord.</small> : null}
        {error ? <Notice tone="error">{error}</Notice> : null}
        <Button type="submit" disabled={pending || !editingSchedule.title.trim()}>Сохранить параметры</Button>
      </form> : null}
      <SourceBadge gathering={gathering} />
      {!sourceKnown ? <Notice tone="warning">{isCapture ? "Онлайн состава ждёт подтверждения."
        : "Онлайн не подтверждён. Отметки о посещении ставятся вручную."}</Notice> : null}
      {isCapture && (!autoCapture || gathering.capture_attendance || phase === "upcoming" || !gathering.starts_at)
        ? <Notice tone={gathering.capture_attendance?.confirmed_count != null ? "success" : "info"}>
        <CaptureAttendance gathering={gathering} />
      </Notice> : null}
      <dl className="gathering-counts">
        {counts.exempt > 0 && <div><dt>Освобождены</dt><dd>{counts.exempt}</dd></div>}
        <div><dt>В игре</dt><dd>{sourceKnown ? counts.online : "—"}</dd></div>
        {gathering.voice_channel_id ? <div><dt>В войсе</dt><dd>{participants.some(row => row.voice_state && row.voice_state !== "unknown")
          ? counts.voice : "—"}</dd></div> : null}
        {!isCapture ? <>
          <div data-tone="success"><dt>Пришли</dt><dd>{counts.attended}</dd></div>
          <div data-tone="danger"><dt>Не пришли</dt><dd>{counts.absent}</dd></div>
          <div><dt>Ждут отметки</dt><dd>{counts.unmarked}</dd></div>
        </> : null}
      </dl>
      {!autoCapture && gathering.rsvp_counts ? <div className="gathering-replies" aria-label="Ответы Discord">
        <strong>Ответы Discord</strong>
        {(Object.keys(rsvpLabels) as Rsvp[]).map(key => <span key={key}>
          {rsvpLabels[key]} <strong>{gathering.rsvp_counts?.[key] ?? 0}</strong>
        </span>)}
      </div> : null}
    </section>
    {gathering.capture_progress ? <CaptureTimeline gathering={gathering} progress={gathering.capture_progress} /> : null}
    {isCapture && gathering.starts_at && phase !== "upcoming" ?
      <GatheringCaptureResult gathering={gathering} disabled={pending || changed} onLinked={reload} /> : null}
    {isCapture && officialPlayers?.length ? <CaptureAttendancePlayers key={gathering.id} players={officialPlayers} /> : null}
    {showHistory ? <GatheringHistory key={gathering.version} gathering={gathering} /> : null}
    <PeoplePanel className={"gathering-panel gathering-people" + (autoCapture ? " gathering-people--auto" : "")}
      aria-label={isCapture ? undefined : "Участники сбора"}
      ref={isCapture ? manualAttendancePanel : undefined}>
      {isCapture ? <summary className="gathering-people__toggle">{autoCapture ? "Состав" : "Состав и ручные отметки"}</summary> : null}
      <div className="gathering-filters">
        <label className="gathering-field">Поиск участника
          <input type="search" placeholder="Ник или Static ID" value={search} onChange={event => setSearch(event.target.value)} />
        </label>
        <label className="gathering-field">Показать
          <select value={filter} onChange={event => setFilter(event.target.value as AttendanceFilter)}>
            {Object.entries(filters).map(([value, label]) => autoCapture && Object.hasOwn(attendanceLabels, value)
              ? null : <option key={value} value={value}>{label}</option>)}
          </select>
        </label>
      </div>
      {voiceSuggestions.length && editable ? <div className="gathering-voice-suggestions">
        <span>В войсе без отметки · {voiceSuggestions.length}</span>
        <Button type="button" variant="secondary" disabled={pending || staleDraft} onClick={() => markRows(Object.fromEntries(
          voiceSuggestions.map(row => [row.static_id, "attended"]),
        ))}>Подтвердить явку</Button>
      </div> : null}
      {shown.length ? <>
        <div className="gathering-member gathering-member--head" aria-hidden="true">
          <span>Участник</span><span>В игре</span><span>Войс</span>
          {!autoCapture ? <><span>Ответ</span><span>{isCapture ? "Ручная отметка" : "Фактическая явка"}</span></> : null}
          <span>Discord</span>
        </div>
        <ul className="gathering-members">
          {shown.map(member => <ParticipantRow key={member.static_id} member={member} mark={member.attendance} autoCapture={autoCapture}
            editable={editable} pending={pending || staleDraft} onMark={mark => onMark(member, mark)} onCopy={copyMention} />)}
        </ul>
      </> : <EmptyState title={participants.length ? "Участники не найдены" : "Участников пока нет"}>
        {participants.length ? "Попробуйте другой фильтр или поиск." : sourceKnown ? "По этому снимку в игре никого нет."
          : "Состав появится после подтверждённой выгрузки Majestic."}
      </EmptyState>}
    </PeoplePanel>
    <section className="gathering-panel gathering-savebar" aria-label="Управление сбором">
      <div className="gathering-actions gathering-overview__actions">
        {!saved ? <>
          {phase !== "needs_close" ? <Button type="button" disabled={pending || staleDraft} onClick={finish}>
            {confirmFinish ? "Подтвердить завершение" : publication ? "Завершить сбор" : "Сохранить сбор"}
          </Button> : null}
          {!autoCapture ? <Button type="button" variant="secondary" disabled={pending || staleDraft || !changed}
            onClick={() => void submit("update")}>Сохранить отметки</Button> : null}
          {confirmFinish && phase !== "needs_close" ? <Button type="button" variant="quiet" onClick={() => setConfirmFinish(false)}>Отмена</Button> : null}
        </> : correcting ? <>
          <Button type="button" disabled={pending || staleDraft || !changed} onClick={() => void submit("update")}>Сохранить исправления</Button>
          <Button type="button" variant="secondary" disabled={pending} onClick={() => { setDraft(null); setCorrecting(false); }}>Отмена</Button>
        </> : <>
          {!autoCapture ? <Button type="button" variant="secondary" disabled={pending}
            onClick={() => setCorrecting(true)}>Исправить отметки</Button> : null}
          {!autoCapture || (!gathering.capture_progress?.result && !gathering.capture_attendance) ?
            <Button type="button" variant="quiet" disabled={pending} onClick={() => void submit("reopen")}>Открыть снова</Button> : null}
        </>}
        {pending ? <small role="status">Сохраняем…</small>
          : retries > 0 ? <small role="status">Повторяем сохранение</small>
          : changed ? <small>Несохранённые отметки</small>
            : saved ? <small>Сохранён <Time value={gathering.saved_at} /></small> : null}
      </div>
      {confirmFinish && !saved && phase !== "needs_close" ? <Notice tone="warning">Участников без отметки: {counts.unmarked}. Их статус сохранится.</Notice> : null}
      {message ? <Notice tone="success">{message}</Notice> : null}
      {copyFallback ? <label className="gathering-field gathering-copy-fallback">
        Скопируйте упоминание из выделенного поля
        <input value={copyFallback} readOnly ref={input => { if (input) { input.focus(); input.select(); } }} />
      </label> : null}
      {error && !staleDraft && !editingSchedule ? <Notice tone="error">{error}</Notice> : null}
      {staleDraft ? <Notice tone="warning">
        <strong>Другой сотрудник обновил сбор.</strong>
        {visibleConflicts.length ? <ul className="gathering-conflicts">
          {visibleConflicts.map(row => <li key={row.static_id}>
            <strong>{participants.find(member => member.static_id === row.static_id)?.name ?? `#${row.static_id}`}</strong>
            <span>{row.attendance_actor_name || "Организатор"} · {attendanceLabels[row.attendance]}</span>
            {row.attendance_updated_at ? <Time value={row.attendance_updated_at} /> : null}
          </li>)}
        </ul> : <p>Загрузите его отметки или оставьте свои изменения и проверьте строки перед сохранением.</p>}
        <div className="gathering-actions">
          <Button type="button" variant="secondary" onClick={() => resolveConflicts(false)}>Загрузить сохранённые отметки</Button>
          <Button type="button" variant="quiet" onClick={() => resolveConflicts(true)}>Оставить мои отметки</Button>
        </div>
      </Notice> : null}
    </section>
  </section>;
}

function CaptureTimeline({ gathering, progress }: { gathering: Gathering; progress: CaptureProgress }) {
  const delivered = progress.pings.filter(ping => ping.state === "sent").length;
  return <section className="gathering-panel gathering-overview" aria-label="Ход автосбора">
    <h2>Ход автосбора</h2>
    <div className="gathering-brief">
      <dl>
        <div><dt>{progress.received_at ? "Уведомление в Telegram" : "Уведомление принято ботом"}</dt>
          <dd><Time value={progress.received_at ?? progress.processed_at} /></dd></div>
        <div><dt>Сбор создан</dt><dd><Time value={gathering.created_at} /></dd></div>
        {progress.pings.length ? <div>
          <dt>Подтверждённые пинги · {delivered} из {progress.pings.length}</dt>
          {progress.pings.map(ping => {
            const url = externalDiscordUrl(ping.url);
            const label = ping.number === 1 ? "Пост с пингом" : `Пинг ${ping.number}`;
            return <dd key={ping.number} className="gathering-actions">
              {url ? <a href={url} target="_blank" rel="noreferrer">{label}</a> : <span>{label}</span>}
              {ping.state === "sent" ? <Time value={ping.sent_at ?? null} />
                : <span>{ping.state === "pending" ? "Ожидает отправки" : "Доставка не подтверждена"}</span>}
              {ping.state === "pending" && ping.retry_at ? <Time value={ping.retry_at} /> : null}
            </dd>;
          })}
        </div> : null}
        <div><dt>Итог из Majestic</dt><dd>{progress.result
          ? <>Матч #{progress.result.match_id} получен <Time value={progress.result.observed_at} /></>
          : "Связь с официальным итогом ещё не подтверждена"}</dd></div>
        {progress.result ? <div><dt>Итог привязан</dt><dd><Time value={progress.result.linked_at} /></dd></div> : null}
        {gathering.saved_at ? <div><dt>Сбор закрыт</dt><dd><Time value={gathering.saved_at} /></dd></div> : null}
      </dl>
    </div>
  </section>;
}

function GatheringCaptureResult({ gathering, disabled, onLinked }: {
  gathering: Gathering; disabled: boolean; onLinked: () => Promise<void>;
}) {
  const path = `${apiPath}/${gathering.id}/capture-result`;
  const resultInfo = useResource<{ result: CaptureResult | null; candidates: CaptureResult[] }>(path, undefined, observationRefresh);
  const [choice, setChoice] = useState<number | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const result = resultInfo.data?.result;
  const candidates = resultInfo.data?.candidates ?? [];
  const resultUrl = externalDiscordUrl(result?.discord_url);

  async function choose(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (choice === null || pending || disabled || !candidates.some(candidate => candidate.match_id === choice)) return;
    setError("");
    setPending(true);
    try {
      await apiRequest(path, {
        method: "POST", headers: { "Idempotency-Key": crypto.randomUUID() },
        body: JSON.stringify({ match_id: choice, version: gathering.version }),
        signal: AbortSignal.timeout(12_000),
      });
    } catch (reason) {
      setError(getErrorMessage(reason));
    } finally {
      await Promise.all([resultInfo.reload(), onLinked()]);
      setPending(false);
    }
  }

  return <section className="gathering-panel gathering-capture-result" aria-label="Итог капта">
    <h2>Итог капта</h2>
    {resultInfo.error ? <ErrorState message={resultInfo.error} onRetry={() => void resultInfo.reload()} />
      : resultInfo.loading && !resultInfo.data ? <LoadingState label="Проверяем итог Majestic" />
        : result ? <>
          <p><strong>{result.outcome === "win" ? "Победа GOD" : result.outcome === "loss" ? "Поражение GOD" : "Капт завершён"}</strong>
            {" · "}{result.opponent} · <Time value={result.played_at} /></p>
          {resultUrl ? <a className="button button--secondary" href={resultUrl} target="_blank" rel="noreferrer">Итог и урон в Discord</a>
            : <p>Итог подтверждён. Публикация в Discord ожидается.</p>}
        </> : candidates.length ? <form onSubmit={choose}>
          {candidates.length > 1 ? <Notice tone="warning">Подходят несколько матчей. Сверьте противника, время и формат.</Notice> : null}
          <label className="gathering-field">Подтверждённые итоги на это время
            <select value={choice ?? ""} onChange={event => setChoice(event.currentTarget.value ? Number(event.currentTarget.value) : null)}
              disabled={disabled || pending} required>
              <option value="">Выберите матч</option>
              {candidates.map(candidate => <option value={candidate.match_id} key={candidate.match_id}>
                {candidate.opponent} · {moscowTime.format(new Date(candidate.played_at))} МСК
                {candidate.direction === "attack" ? " · атака" : candidate.direction === "defense" ? " · оборона" : ""}
                {" · #"}{candidate.match_id}
              </option>)}
            </select>
          </label>
          {disabled && !gathering.auto_capture ? <small>Сначала сохраните отметки явки.</small> : null}
          <Button type="submit" disabled={disabled || pending || choice === null || !candidates.some(candidate => candidate.match_id === choice)}>
            {pending ? "Сохраняем…" : gathering.status === "saved" ? "Привязать итог" : "Привязать итог и завершить сбор"}
          </Button>
        </form> : <p>Ждём подтверждённый итог Majestic.</p>}
    {error ? <Notice tone="error">{error}</Notice> : null}
  </section>;
}

function GatheringDetail({ id }: { id: string }) {
  const resource = useResource<{ gathering: Gathering }>(apiPath + "/" + id, undefined, observationRefresh);
  if (resource.data) return <GatheringWorkspace server={resource.data.gathering} reload={resource.reload} />;
  return <section className="gatherings-page">
    <BackToGatherings />
    {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} />
      : <LoadingState label="Открываем сбор" />}
  </section>;
}

export function StaffGatheringsPage() {
  const { me } = useAuth();
  const { gatheringId } = useParams();
  if (!me?.permissions.leadership && !me?.permissions.superadmin) return <Notice tone="error">Сборы доступны руководству GOD.</Notice>;
  if (!gatheringId) return <GatheringArchive />;
  if (gatheringId === "new") return <NewGathering />;
  if (!gatheringIdPattern.test(gatheringId)) return <section className="gatherings-page">
    <BackToGatherings />
    <EmptyState title="Сбор не найден">Откройте сбор из истории.</EmptyState>
  </section>;
  return <GatheringDetail key={gatheringId} id={gatheringId} />;
}
