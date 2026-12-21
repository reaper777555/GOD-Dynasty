import { useEffect, useRef, useState, type FormEvent } from "react";
import { useSearchParams } from "react-router-dom";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice, StatusMark } from "../components/ui";
import { useMutationState, useResource } from "../hooks";
import "./capture-replays.css";

type ReviewFilter = "" | "pending" | "reviewed";
type AuthorStatus = "member" | "left" | "no_role" | "unknown";
type FeedbackMode = "review" | "direct";

interface Replay {
  id: string;
  author_id: string;
  display_name: string;
  static_id: string | null;
  character_name: string | null;
  identity_status: "verified" | "unverified" | "conflict";
  url: string;
  provider: string;
  embed_url: string | null;
  discord_url: string | null;
  submission_source?: "discord_form" | "discord_message";
  moment?: string | null;
  start_seconds?: number | null;
  submitted_at: string;
  review_status: "pending" | "reviewed";
}

interface Feedback {
  id: string;
  mode: FeedbackMode | "ack" | "archive";
  text: string;
  staff_id: string;
  created_at: string;
  status: "pending" | "processing" | "sent" | "dead" | "skipped";
}

interface LogPerson { name: string; static_id?: string | null }

interface LogRow {
  ordinal: number;
  operation: string;
  occurred_local: string;
  occurred_at: string | null;
  participant?: LogPerson;
  initiator?: LogPerson;
}

interface ReplayList { items: Replay[]; next_offset: number | null }

interface ReplayLogs {
  status: "ready" | "unavailable" | "identity_unverified";
  entries: LogRow[];
  coverage?: "complete" | "partial";
  next_before?: number | null;
  verification?: { status: "awaiting_roster"; observed_at: string | null };
}

interface ReplayDetail {
  replay: Replay;
  feedback: Feedback[];
  can_ack?: boolean;
  author_status?: AuthorStatus;
  logs: ReplayLogs;
}

const endpoint = "/api/admin/capture-replays";
const pageSize = 20;
const textLimit = 1300;
const pollIntervalMs = 15_000;
const moscow = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "short", timeStyle: "short", timeZone: "Europe/Moscow",
});
const filters: { value: ReviewFilter; title: string }[] = [
  { value: "", title: "Все" }, { value: "pending", title: "В очереди" }, { value: "reviewed", title: "Закрытые" },
];
const providerNames: Record<string, string> = {
  youtube: "YouTube", twitch: "Twitch", rutube: "Rutube", vk: "VK Видео", vkvideo: "VK Видео", streamable: "Streamable",
};
const youtubeHosts = new Set(["youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtube-nocookie.com"]);
const videoHosts = new Set([
  "twitch.tv", "www.twitch.tv", "clips.twitch.tv", "rutube.ru", "www.rutube.ru",
  "vk.com", "www.vk.com", "vkvideo.ru", "www.vkvideo.ru", "streamable.com", "www.streamable.com",
]);
const feedbackStatus = {
  skipped: { label: "Без ЛС", tone: "neutral", receipt: "Уведомление не отправлялось" },
  pending: { label: "В очереди", tone: "warning", receipt: "Ожидает отправки в Discord" },
  processing: { label: "Отправляется", tone: "warning", receipt: "Отправляется в Discord" },
  sent: { label: "Доставлено", tone: "success", receipt: "Доставлено в личные сообщения Discord" },
  dead: { label: "Доставка не удалась", tone: "danger", receipt: "Доставка в Discord не удалась" },
} as const;

function timestamp(value: string) {
  const date = new Date(value);
  return Number.isFinite(date.getTime()) ? moscow.format(date) : "—";
}

function logTimestamp(row: LogRow) {
  if (row.occurred_at) return timestamp(row.occurred_at);
  const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}:\d{2})$/u.exec(row.occurred_local);
  return match ? `${match[3]}.${match[2]}.${match[1]}, ${match[4]}` : row.occurred_local || "—";
}

function readSecureUrl(value: string | null): URL | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" && !url.username && !url.password && !url.port ? url : null;
  } catch {
    return null;
  }
}

// Discord nicknames often end with the same Static ID as the verified record.
function cleanName(value: string, id: string | null) {
  const match = /\s*(?:[|·•┃｜]\s*#?|#)\s*(\d{1,10})\s*$/u.exec(value);
  return match && match[1] === id ? value.slice(0, match.index).trim() || value : value;
}

function participantName(replay: Replay) {
  const name = replay.identity_status === "verified" && replay.character_name
    ? replay.character_name : replay.display_name || "Участник Discord";
  return cleanName(name, replay.static_id);
}

function reviewMark(replay: Replay) {
  return replay.review_status === "reviewed"
    ? <span className="rd-status is-reviewed"><Icon name="check" width={12} height={12} />Закрыт</span>
    : <span className="rd-status">В очереди</span>;
}

// Older API responses only had a display time or range. New responses share
// start_seconds with the authenticated player document.
function replayStart(replay: Replay) {
  if (replay.start_seconds !== undefined) {
    const start = replay.start_seconds;
    return start && Number.isSafeInteger(start) && start > 0 ? start : 0;
  }
  const first = replay.moment?.split(/[-–—]/u, 1)[0]?.trim();
  if (!first || !/^\d{1,3}:[0-5]\d(?::[0-5]\d)?$/u.test(first)) return 0;
  return first.split(":").reduce((seconds, part) => seconds * 60 + Number(part), 0);
}

function replaySource(replay: Replay) {
  const video = readSecureUrl(replay.url);
  if (!video) return null;
  if (replay.provider !== "youtube") return videoHosts.has(video.hostname) ? video.href : null;
  if (!youtubeHosts.has(video.hostname)) return null;
  const path = video.pathname.replace(/^\/+|\/+$/gu, "");
  const ids = video.searchParams.getAll("v");
  const id = video.hostname === "youtu.be" ? path
    : path === "watch" && ids.length === 1 ? ids[0]
    : /^(?:shorts|embed|live)\/([\w-]{11})$/u.exec(path)?.[1];
  if (!id || !/^[\w-]{11}$/u.test(id)) return null;
  const start = replayStart(replay);
  return "https://www.youtube.com/watch?v=" + id + (start ? "&t=" + start + "s" : "");
}

function ReplayPlayer({ replay, pin }: { replay: Replay; pin: () => void }) {
  const [playing, setPlaying] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const playerPath = `${endpoint}/${encodeURIComponent(replay.id)}/player`;
  const canPlayHere = replay.embed_url === playerPath;
  const source = replaySource(replay);
  const youtube = replay.provider === "youtube" && !!source;
  const provider = providerNames[replay.provider] ?? "Источник";
  return <section className="rd-video" aria-label="Видео отката">
    {canPlayHere ? <div className="rd-screen">
      {playing ? <iframe key={attempt} allowFullScreen title={`Откат — ${participantName(replay)}`} src={playerPath}
        allow="fullscreen; encrypted-media; picture-in-picture" />
        : <button className="rd-play" type="button" onClick={() => { pin(); setPlaying(true); }}>
          <span aria-hidden="true" />Смотреть откат
        </button>}
    </div> : <Notice tone="warning">{source
      ? "Откройте запись на сайте видеосервиса."
      : "Ссылка на запись недоступна."}</Notice>}
    <div className={youtube ? "rd-meta rd-youtube" : "rd-meta"}>
      {replay.moment ? <span className="rd-timecode"><Icon name="audit" width={15} height={15} />
        <span>Момент</span> <strong>{replay.moment}</strong></span>
        : playing && youtube ? null : <span>Запись капта</span>}
      {source && <div className="rd-source">
        {youtube && playing && <span className="rd-signin">Просит войти?</span>}
        <a href={source} target="_blank" rel="noopener noreferrer" className="rd-link"
          title={`Открыть на ${provider} в новой вкладке`} onClick={pin}>
          Открыть на {provider}<Icon name="arrow" width={15} height={15} />
        </a>
        {youtube && playing && <button className="rd-refresh" type="button" onClick={() => setAttempt(n => n + 1)}
          aria-label="Перезагрузить плеер" title="Перезагрузить плеер"><Icon name="refresh" width={16} height={16} /></button>}
      </div>}
    </div>
  </section>;
}

function GameLogs({ logs, replayId, recheck }: { logs: ReplayLogs; replayId: string; recheck: () => void }) {
  const older = useMutationState();
  const [archive, setArchive] = useState<ReplayLogs | null>(null);
  const [restrictedSnapshot, setRestrictedSnapshot] = useState<ReplayLogs | null>(null);
  const status = restrictedSnapshot === logs ? "identity_unverified" : logs.status;
  const coverage = archive?.coverage ?? logs.coverage;
  const nextBefore = archive ? archive.next_before : logs.next_before;
  const entries = new Map(archive?.entries.map(row => [row.ordinal, row]));
  for (const row of logs.entries) entries.set(row.ordinal, row);
  const displayed = [...entries.values()].sort((left, right) => right.ordinal - left.ordinal);

  function showOlder() {
    if (status !== "ready" || nextBefore == null || older.pending) return;
    function revokeLogs() {
      setArchive(null);
      setRestrictedSnapshot(logs);
      recheck();
    }
    void older.run(async () => {
      try {
        const result = await apiRequest<{ logs: ReplayLogs }>(
          `${endpoint}/${encodeURIComponent(replayId)}/logs?before=${nextBefore}`,
          { signal: AbortSignal.timeout(15_000) },
        );
        const page = result.logs;
        if (page.status === "identity_unverified") {
          revokeLogs();
        } else if (page.status === "unavailable") {
          throw new Error("Не удалось загрузить более ранние записи журнала.");
        } else if (page.next_before != null && page.next_before >= nextBefore) {
          throw new Error("Не удалось определить более ранние записи журнала.");
        } else {
          setArchive({ ...page, entries: [...displayed, ...page.entries] });
        }
      } catch (error) {
        if (error instanceof ApiError && (error.status === 401 || error.status === 403 || error.status === 404)) {
          revokeLogs();
        } else {
          throw error;
        }
      }
    }, "");
  }

  return <section className="rd-logs rd-panel" aria-label="Логи планшета">
    <div className="rd-title"><h3><Icon name="activity" width={17} height={17} />Логи планшета</h3>
      {status === "ready" && <span>Majestic · МСК</span>}</div>
    {status !== "ready" ? <Notice tone="info">{status === "identity_unverified"
      ? "Логи доступны при подтверждённом Static ID и активной роли семьи."
      : "Не удалось загрузить логи Majestic. Они обновятся после восстановления связи."}</Notice>
      : !displayed.length ? <p className="capture-replays__muted">{nextBefore != null
        ? "В проверенной части журнала совпадений пока нет." : "По этому Static ID в сохранённом журнале совпадений нет."}</p>
        : <ol className="capture-replays__logs" tabIndex={0} aria-label="Записи журнала Majestic">
          {displayed.map(row => <li key={row.ordinal}>
            <time dateTime={row.occurred_at ?? undefined}>{logTimestamp(row)}</time>
            <div>
              <strong>{row.operation}</strong>
              {row.initiator ? <span>Кто выполнил · {row.initiator.name}{row.initiator.static_id ? ` #${row.initiator.static_id}` : ""}</span> : null}
              {row.participant ? <span>Участник · {row.participant.name}{row.participant.static_id ? ` #${row.participant.static_id}` : ""}</span> : null}
            </div>
          </li>)}
        </ol>}
    {status === "ready" && (coverage === "partial" || nextBefore != null || older.error) ? <div className="capture-replays__log-actions">
      {coverage === "partial" ? <small className="capture-replays__muted">Сохранена только часть журнала Majestic.</small> : null}
      {older.error ? <Notice tone="error">{older.error}</Notice> : null}
      {nextBefore != null ? <Button variant="secondary" type="button" disabled={older.pending} onClick={showOlder}>
        {older.pending ? "Ищем записи…" : "Искать раньше"}
      </Button> : null}
    </div> : null}
  </section>;
}

type Draft = { text: string; key?: string; sending?: boolean; error?: string };
type DraftBook = { items: Map<string, Draft>; changed: () => void };

function FeedbackForm({ authorStatus, replay, messages, drafts, afterSubmit, canAck, recheck }: {
  authorStatus: AuthorStatus; canAck: boolean; recheck: () => void;
  replay: Replay; messages: readonly Feedback[]; drafts: DraftBook; afterSubmit: (feedback: Feedback) => void;
}) {
  const [mode, setMode] = useState<FeedbackMode>("review");
  const [submittedId, setSubmittedId] = useState<string>();
  const target = JSON.stringify([replay.id, replay.author_id, mode]);
  const draft = drafts.items.get(target);
  const text = draft?.text ?? "";
  const ackKey = JSON.stringify([replay.id, replay.author_id, "ack"]);
  const ack = drafts.items.get(ackKey);
  const archiveKey = JSON.stringify([replay.id, replay.author_id, "archive"]);
  const archive = drafts.items.get(archiveKey);
  const pending = Boolean(draft?.sending || ack?.sending || archive?.sending);
  const absent = authorStatus === "left" || authorStatus === "no_role";
  const decision = messages.find(entry => entry.mode !== "direct");
  const closed = replay.review_status === "reviewed" || Boolean(decision);
  const error = draft?.error || (!closed && ack?.error);
  const reviewer = decision && /^\d{17,20}$/u.test(decision.staff_id) ? decision.staff_id : null;
  const receipt = submittedId ? messages.find(entry => entry.id === submittedId) : undefined;

  function updateText(value: string) {
    if (drafts.items.get(target)?.sending) return;
    const next = Array.from(value).slice(0, textLimit).join("");
    if (next) drafts.items.set(target, { text: next, key: text.trim() === next.trim() ? draft?.key : undefined });
    else drafts.items.delete(target);
    setSubmittedId(undefined);
    drafts.changed();
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    await deliver(mode);
  }

  async function deliver(action: Feedback["mode"]) {
    const isClosure = action === "ack" || action === "archive";
    if (action === "archive" ? !absent : authorStatus !== "member") return;
    const key = action === "archive" ? archiveKey : action === "ack" ? ackKey : target;
    if (pending || (isClosure && (!canAck || closed))) return;
    if (isClosure && !drafts.items.has(key)) drafts.items.set(key, { text: "" });
    const current = drafts.items.get(key);
    const body = current?.text.trim();
    if (!current || (!isClosure && !body) || current.sending) return;
    current.key ??= crypto.randomUUID();
    current.sending = true;
    drafts.changed();
    current.error = undefined;
    setSubmittedId(undefined);
    try {
      const response = await apiRequest<{ feedback: Feedback }>(
        `${endpoint}/${encodeURIComponent(replay.id)}/feedback`,
        {
          method: "POST",
          headers: { "Idempotency-Key": current.key },
          body: JSON.stringify({
            request_id: current.key, mode: action, text: isClosure ? undefined : body,
            pending_only: action === "review" ? !closed : undefined,
          }),
          signal: AbortSignal.timeout(15_000),
        },
      );
      drafts.items.delete(key);
      if (action === "review") drafts.items.delete(ackKey);
      setSubmittedId(response.feedback.id);
      afterSubmit(response.feedback);
    } catch (requestError) {
      if (isClosure || (requestError instanceof ApiError && [401, 403, 404, 409, 503].includes(requestError.status))) recheck();
      current.error = requestError instanceof ApiError ? requestError.message : isClosure
        ? "Не удалось подтвердить закрытие. Повторите попытку." : "Не удалось подтвердить отправку. Текст сохранён в форме. Попробуйте ещё раз.";
    } finally {
      current.sending = false;
      drafts.changed();
    }
  }

  return <section className="rd-reply rd-panel" aria-label="Сообщение игроку">
    {closed ? <div className="rd-closed" role="status">
      <strong><Icon name="check" width={16} height={16} />
        {decision?.mode === "archive" ? "Закрыт без ЛС" : decision?.mode === "ack" ? "Закрыт без отзыва" : decision ? "Закрыт с отзывом" : "Откат закрыт"}
      </strong>
      {decision && <span>{timestamp(decision.created_at)} МСК · {reviewer
        ? <a href={`https://discord.com/users/${reviewer}`} target="_blank" rel="noreferrer" className="rd-link">{decision?.mode === "archive" ? "Кто закрыл" : "Кто посмотрел"}<Icon name="arrow" width={14} height={14} /></a>
        : "Проверено"}</span>}
      {decision?.mode === "ack" && <span className={decision.status === "dead" ? "rd-error" : ""}>
        {feedbackStatus[decision.status].receipt}
      </span>}
    </div> : canAck && authorStatus === "member" ? <div className="rd-ack">
      <Button variant="secondary" type="button" disabled={pending} icon="check" onClick={() => void deliver("ack")}>
        {ack?.sending ? "Закрываем…" : "Ознакомился"}
      </Button>
      <p className="rd-note">Закрыть без отзыва. Игрок получит ссылку на ваш профиль Discord для вопросов.</p>
    </div> : null}
    {authorStatus !== "member" ? <div className="rd-unavailable">
      <h3 role="status">{authorStatus === "left" ? "Игрок покинул сервер Discord" :
        authorStatus === "no_role" ? "У игрока нет роли семьи" : "Не удалось проверить роль в Discord"}</h3>
      <p className="rd-note">{!absent
        ? "Повторите проверку, чтобы отправить сообщение или закрыть откат."
        : !closed && canAck ? "Бот не напишет игроку. В истории останется, кто закрыл откат и когда."
          : "Отправка сообщений недоступна."}</p>
      {!!text && <p className="rd-note">Черновик сохранён в этой вкладке.</p>}
      {absent && !closed && canAck && <>
        {archive?.error && <Notice tone="error">{archive.error}</Notice>}
        <Button type="button" disabled={pending} icon="check" onClick={() => void deliver("archive")}>
          {archive?.sending ? "Закрываем…" : "Закрыть без ЛС"}
        </Button>
      </>}
      <Button type="button" disabled={pending} variant="secondary" onClick={recheck}>Проверить снова</Button>
    </div> : <>
    <div className="rd-title"><h3>Ответ игроку</h3><span>ЛС Discord</span></div>
    <form onSubmit={submit} className="rd-form">
      <fieldset disabled={pending} className="rd-toggle">
        <legend className="sr-only">Тип сообщения</legend>
        {(["review", "direct"] as const).map(item => <label key={item}>
          <input type="radio" name="replay-message-type" checked={mode === item}
            onChange={() => { setMode(item); setSubmittedId(undefined); }} />
          <span>{item === "review" ? "Отзыв на откат" : "Написать напрямую"}</span>
        </label>)}
      </fieldset>
      <p className="rd-note" id="rd-note">{mode === "review"
        ? closed ? "Откат закрыт. Можно дополнить разбор и отправить игроку отзыв со ссылкой." : "Отзыв со ссылкой на запись закроет откат."
        : "Личное сообщение без ссылки. Статус разбора не изменится."}</p>
      <label htmlFor="replay-feedback" className="sr-only">Текст сообщения</label>
      <textarea id="replay-feedback" value={text} disabled={pending} rows={4} maxLength={textLimit * 2}
        aria-describedby="rd-note" onChange={event => updateText(event.target.value)}
        placeholder={mode === "review" ? "Что получилось и что стоит улучшить?" : "Что уточнить у игрока?"} />
      <div className="rd-recipient">
        <span>Кому в Discord <strong title={replay.display_name}>{cleanName(replay.display_name, replay.static_id) || participantName(replay)}</strong></span>
        <span>{Array.from(text).length} / {textLimit}</span>
      </div>
      {error ? <Notice tone="error">{error}</Notice> : null}
      {receipt && receipt.mode !== "ack" && receipt.mode !== "archive" ? <Notice tone={receipt.status === "sent" ? "success" : receipt.status === "dead" ? "error" : "info"}>
        {receipt.mode === "review" ? "Отзыв" : "Сообщение"} · {feedbackStatus[receipt.status].receipt}
      </Notice> : null}
      <Button type="submit" disabled={pending || !text.trim()} icon="arrow">
        {draft?.sending ? "Отправляем…" : mode === "review" ? "Отправить отзыв" : "Отправить сообщение"}
      </Button>
    </form>
    </>}
  </section>;
}

function ReplayIdentity({ replay, verification, onConfirm }: {
  replay: Replay;
  verification: ReplayLogs["verification"];
  onConfirm: () => void;
}) {
  const mutation = useMutationState();
  const [remember, setRemember] = useState(false);
  const staticId = replay.static_id;
  const waiting = verification?.status === "awaiting_roster";
  const canConfirm = replay.identity_status === "unverified" && staticId && /^[1-9]\d{0,9}$/u.test(staticId);
  return <section className="rd-check rd-panel" aria-label="Логи планшета">
    <div className="rd-title"><h3><Icon name="activity" width={17} height={17} />Логи планшета</h3>
      <span>{replay.identity_status === "conflict" ? "Данные расходятся" : waiting ? "Ждём состав" : "Нужна сверка"}</span>
    </div>
    {canConfirm && waiting ? <p>Static ID сохранён. Подтверждение станет доступно после обновления состава Majestic.
      {verification.observed_at ? <> Последняя сверка <time dateTime={verification.observed_at}>
        {timestamp(verification.observed_at)} МСК
      </time>.</> : null}</p>
    : canConfirm ? <>
      <div className="rd-candidate">
        <span>Static ID для проверки <strong>#{staticId}</strong></span>
        {replay.character_name && <span>Кандидат из состава Majestic <strong>{replay.character_name}</strong></span>}
      </div>
      <p>Сверьте номер с автором отката перед подтверждением.</p>
      <div className="rd-confirm">
        <label><input type="checkbox" checked={remember} disabled={mutation.pending}
          onChange={event => setRemember(event.target.checked)} />
          <span>Запомнить связь для следующих откатов</span>
        </label>
        <Button type="button" variant="secondary" disabled={mutation.pending || Boolean(mutation.message)}
          onClick={() => void mutation.run(async () => {
            await apiRequest(`${endpoint}/${encodeURIComponent(replay.id)}/identity`, {
              method: "POST", body: JSON.stringify(remember ? { static_id: staticId, remember: true } : { static_id: staticId }),
              signal: AbortSignal.timeout(15_000),
            });
            onConfirm();
            return true;
          }, "Static ID подтверждён.")}>{mutation.pending ? "Сверяем состав…" : "Подтвердить Static ID"}</Button>
      </div>
    </> : <p>{replay.identity_status === "conflict"
      ? "Данные о Static ID расходятся. Сверьте номер и ник с игроком перед новым откатом."
      : "Попросите игрока повторно отправить откат через форму Discord и указать Static ID."}</p>}
    <small>Логи доступны при подтверждённом Static ID и активной роли семьи.</small>
    {mutation.error ? <Notice tone="error">{mutation.error}</Notice> : null}
    {mutation.message ? <Notice tone="success">{mutation.message}</Notice> : null}
  </section>;
}

function ReplayCard({ data, drafts, pin, refresh }: {
  data: ReplayDetail; drafts: DraftBook; pin: () => void; refresh: () => void;
}) {
  const [recent, setRecent] = useState<Feedback[]>([]);
  const { replay, logs, feedback } = data;
  const heading = participantName(replay);
  const fromForm = replay.submission_source === "discord_form";
  const discord = fromForm ? null : readSecureUrl(replay.discord_url);
  const source = discord?.hostname === "discord.com" && /^\/channels\/(?:\d{17,20}\/){2}\d{17,20}\/?$/u.test(discord.pathname)
    ? discord.href : null;
  const recipient = /^\d{17,20}$/u.test(replay.author_id) ? `https://discord.com/users/${replay.author_id}` : null;
  useEffect(() => {
    setRecent(items => items.length ? items.filter(item => !feedback.some(saved => saved.id === item.id)) : items);
  }, [feedback]);
  const messages = [...recent.filter(item => !feedback.some(saved => saved.id === item.id)), ...feedback];
  const authorStatus = data.author_status ?? "unknown";
  const member = authorStatus === "member";
  const verifying = member && replay.identity_status === "unverified" && logs.verification?.status !== "awaiting_roster";
  const verified = member && replay.identity_status === "verified";
  return <>
    <header className="capture-replays__detail-head rd-head">
      <div>
        <div className="rd-person">
          <h2>{heading}</h2>
          {verifying && replay.static_id && <a className="rd-jump" href="#rd-verification" onClick={event => {
            event.preventDefault();
            const check = document.getElementById("rd-verification");
            check?.scrollIntoView?.({ block: "nearest" });
            check?.focus({ preventScroll: true });
          }}>Сверить ID для логов ↓</a>}
          {replay.static_id && !verifying && <span className="rd-id">
            {verified && <Icon name="check" width={13} height={13} />}Static ID #{replay.static_id}
          </span>}
        </div>
        <div className="rd-info">
          <time dateTime={replay.submitted_at}>{timestamp(replay.submitted_at)} МСК</time>
          {fromForm ? <span title="Отправлено через форму Discord">Форма Discord</span> : source ?
            <a href={source} className="rd-link" target="_blank" rel="noreferrer">Сообщение в Discord<Icon name="arrow" width={14} height={14} /></a>
            : replay.submission_source === "discord_message" ? <span>Сохранено из сообщения Discord</span> : null}
        </div>
      </div>
      {recipient && <a href={recipient} target="_blank" rel="noreferrer" className="rd-link rd-profile" aria-label="Профиль Discord" title={replay.display_name}>
        <span>Discord · {cleanName(replay.display_name, replay.static_id) || "Профиль"}</span><Icon name="arrow" width={15} height={15} />
      </a>}
    </header>
    <div className="rd-columns">
      <ReplayPlayer replay={replay} pin={pin} />
      {member && <div className="rd-verification" id="rd-verification" tabIndex={-1}>
        {verified ? <GameLogs key={`${replay.static_id}:${logs.status}`} logs={logs} replayId={replay.id} recheck={refresh} />
          : <ReplayIdentity key={`${replay.static_id}:${replay.identity_status}:${logs.verification?.status}`}
              replay={replay} verification={logs.verification} onConfirm={refresh} />}
      </div>}
      <div className="rd-comms">
        <FeedbackForm authorStatus={authorStatus} replay={replay} canAck={data.can_ack === true} recheck={refresh} drafts={drafts} messages={messages} afterSubmit={item => {
          setRecent(items => [item, ...items.filter(previous => previous.id !== item.id)]);
          refresh();
        }} />
        {messages.length > 0 && <section className="rd-history rd-panel" aria-label="История сообщений">
          <div className="rd-title"><h3>История сообщений</h3><span>{messages.length}</span></div>
          <ol className="capture-replays__messages" tabIndex={0} aria-label="История разбора">
            {messages.map(entry => <li key={entry.id}>
              <div>
                <strong>{entry.mode === "archive" ? "Закрытие отката" : entry.mode === "review" ? "Отзыв" : entry.mode === "ack" ? "Ознакомился" : "Личное сообщение"}</strong>
                <StatusMark label={feedbackStatus[entry.status].label} tone={feedbackStatus[entry.status].tone} />
              </div>
              {(entry.mode === "ack" || entry.mode === "archive") && /^\d{17,20}$/u.test(entry.staff_id)
                ? <p><a className="rd-link" href={`https://discord.com/users/${entry.staff_id}`} target="_blank" rel="noreferrer">
                  Профиль проверяющего<Icon name="arrow" width={14} height={14} /></a></p> : <p>{entry.text}</p>}
              <time dateTime={entry.created_at}>{timestamp(entry.created_at)} МСК</time>
            </li>)}
          </ol>
        </section>}
      </div>
    </div>
  </>;
}

const narrowScreen = "(max-width: 920px)";
const noCache: RequestInit = { cache: "no-store" };

export function CaptureReplaysPage() {
  const { me } = useAuth();
  if (!me?.permissions.capture_replays && !me?.permissions.staff && !me?.permissions.superadmin) {
    return <Notice tone="error">Для просмотра откатов нужна роль KOLLER или права сотрудника GOD.</Notice>;
  }
  return <ReplayDesk key={me.user.id} />;
}

function ReplayDesk() {
  const [params, setParams] = useSearchParams();
  const [query, setQuery] = useState("");
  const [search, setSearch] = useState("");
  const [filter, setFilter] = useState<ReviewFilter>("");
  const [offsets, setOffsets] = useState([0]);
  const offset = offsets[offsets.length - 1];
  const [automatic, setAutomatic] = useState<{ list: string; id?: string }>();
  const [pinned, setPinned] = useState<string>();
  const [mobile, setMobile] = useState(() => Boolean(window.matchMedia?.(narrowScreen).matches));
  const [, redraw] = useState(0);
  const [drafts] = useState<DraftBook>(() => ({ items: new Map(), changed: () => redraw(n => n + 1) }));
  const inbox = useRef<HTMLElement>(null);
  const detail = useRef<HTMLElement>(null);
  const lastRow = useRef<HTMLButtonElement | null>(null);
  const listTop = useRef(0);
  const queryParams = new URLSearchParams({ q: search, status: filter, offset: String(offset), limit: String(pageSize) });
  const listKey = queryParams.toString();
  const view = useResource<ReplayList>(`${endpoint}?${listKey}`, noCache, { pollIntervalMs });
  const rows = view.data?.items ?? [];
  const explicit = params.get("replay");
  const requested = explicit && /^[\w-]{1,80}$/u.test(explicit) ? explicit : null;
  const implicit = view.loading && !view.data || automatic?.list === listKey ? automatic?.id ?? rows[0]?.id : rows[0]?.id;
  const selected = requested ?? (mobile ? undefined : pinned ?? implicit);
  const position = rows.findIndex(item => item.id === selected);
  const outside = selected && position < 0 && view.data;
  const card = useResource<ReplayDetail>(selected ? `${endpoint}/${encodeURIComponent(selected)}?archive=1` : null,
    noCache, { pollIntervalMs, clearOnNotFound: true });
  const detailData = card.data?.replay.id === selected ? card.data : null;

  function choose(replay?: string, replace = false) {
    const next = new URLSearchParams(params);
    if (replay) next.set("replay", replay);
    else next.delete("replay");
    setParams(next, { preventScrollReset: true, replace });
    setPinned(undefined);
  }
  function changeList(pages: number[]) {
    setOffsets(pages);
    if (requested && requested !== pinned) choose(undefined, true);
    const list = inbox.current?.querySelector("ul");
    if (list) list.scrollTop = 0;
  }
  function applySearch(value: string) {
    if (value.trim() === search) return;
    setSearch(value.trim());
    changeList([0]);
  }
  // A request can settle after the reviewer switched cards and came back.
  // Refresh current resources, never a disposed instance of useResource.
  const currentResources = useRef({ view, card });
  useEffect(() => { currentResources.current = { view, card }; });
  function refresh() {
    void currentResources.current.view.reload();
    void currentResources.current.card.reload();
  }
  useEffect(() => {
    const media = window.matchMedia?.(narrowScreen);
    const resize = () => setMobile(Boolean(media?.matches));
    media?.addEventListener?.("change", resize);
    return () => media?.removeEventListener?.("change", resize);
  }, []);
  useEffect(() => {
    if (query.trim() === search) return;
    const timer = window.setTimeout(() => applySearch(query), 250);
    return () => window.clearTimeout(timer);
  }, [query, search, requested, pinned]);

  // Keep the selected author stable across incoming submissions, even if a
  // review just removed the clip from the pending filter. Never reuse their form.
  useEffect(() => {
    if (view.data && (automatic?.list !== listKey || (!automatic.id && rows[0]))) {
      setAutomatic({ list: listKey, id: rows[0]?.id });
    }
  }, [automatic, listKey, view.data]);

  useEffect(() => {
    setPinned(undefined);
    if (requested) {
      detail.current?.focus({ preventScroll: true });
      if (window.scrollY > 0) window.scrollTo({ top: 0 });
      if (!mobile) inbox.current?.querySelector<HTMLElement>('[aria-current="true"]')?.scrollIntoView?.({ block: "nearest" });
    } else if (mobile && lastRow.current) {
      const row = lastRow.current;
      const list = inbox.current?.querySelector("ul");
      if (list) list.scrollTop = listTop.current;
      (row.isConnected ? row : inbox.current?.querySelector("input"))?.focus({ preventScroll: true });
      window.scrollTo({ top: 0 });
    }
  }, [requested, mobile]);

  const refreshButton = <button className="rd-refresh" type="button" onClick={refresh} disabled={view.loading || card.loading}
        aria-label="Обновить откаты" title="Обновить откаты"><Icon name="refresh" width={16} height={16} /><span>Обновить</span></button>
  return <div className="capture-replays replay-desk" data-open={requested ? "yes" : "no"}>
    <h1 className="sr-only">Откаты с каптов</h1>
    <div className="rd-layout">
      <section ref={inbox} className="capture-replays__inbox rd-inbox rd-panel" aria-label="Присланные откаты">
        <div className="rd-inbox-head">
          <div className="rd-search"><form role="search" onSubmit={event => { event.preventDefault(); applySearch(query); }}>
            <label htmlFor="replay-search" className="sr-only">Поиск по персонажу, нику Discord или Static ID</label>
            <Icon name="search" width={17} height={17} />
            <input id="replay-search" type="search" value={query} placeholder="Ник или Static ID" maxLength={100}
              onChange={event => setQuery(event.target.value)} autoComplete="off" />
          </form>{refreshButton}</div>
          <div className="rd-toggle" role="group" aria-label="Статус разбора">
            {filters.map(item => <button type="button" key={item.value} aria-pressed={item.value === filter}
              onClick={() => { if (filter !== item.value) { setFilter(item.value); changeList([0]); } }}>{item.title}</button>)}
          </div>
        </div>
        {view.loading && !view.data ? <LoadingState label="Загружаем откаты" /> : null}
        {view.error && !view.data ? <ErrorState message={view.error} onRetry={() => void view.reload()} /> : null}
        {view.data && !rows.length ? <EmptyState title={view.data.next_offset !== null
          ? "На этой странице совпадений нет" : search || filter ? "Откаты не найдены" : "Откатов пока нет"}>
          {view.data.next_offset !== null ? "Проверьте более ранние откаты." : search || filter
            ? "Измените запрос или статус разбора."
            : "В Discord откройте канал «откаты-с-каптов», нажмите «Отправить откат» и вставьте ссылку на видео."}
        </EmptyState> : null}
        {!!rows.length && <ul className="rd-list">
          {rows.map(item => {
            const replay = detailData && selected === item.id ? detailData.replay : item;
            const heading = participantName(replay);
            return <li key={item.id}>
              <button type="button" className="capture-replays__item rd-row" aria-label={[heading, replay.static_id ? `#${replay.static_id}` : "Без ID", replay.identity_status === "conflict" ? "Сверить ID" : replay.identity_status !== "verified" ? "На проверке" : "", timestamp(replay.submitted_at), item.review_status === "reviewed" ? "Закрыт" : "В очереди"].filter(Boolean).join(" ")} aria-current={selected === item.id ? "true" : undefined}
                onClick={event => {
                  lastRow.current = event.currentTarget;
                  listTop.current = event.currentTarget.closest("ul")?.scrollTop ?? 0;
                  choose(item.id, Boolean(requested));
                  if (!mobile && window.scrollY > 0) window.scrollTo({ top: 0 });
                }}>
                <strong title={heading}>{heading}</strong>
                <time dateTime={replay.submitted_at} title={timestamp(replay.submitted_at) + " МСК"}>
                  {timestamp(replay.submitted_at).replace(/\.\d{4},/u, "")}
                </time>
                <span className="rd-sub">
                  {replay.static_id ? `#${replay.static_id}` : "Без ID"}
                  {replay.identity_status !== "verified" && <span className="rd-check-label">{replay.identity_status === "conflict" ? "Сверить ID" : "На проверке"}</span>}
                </span>
                {reviewMark(item)}
              </button>
            </li>;
          })}
        </ul>}
        {view.data && (offset > 0 || view.data.next_offset !== null) && <div className="rd-pager">
          <button type="button" disabled={!offset} onClick={() => changeList(offsets.slice(0, -1))}>Назад</button>
          <span>Страница {offsets.length}</span>
          <button type="button" disabled={view.data.next_offset === null}
            onClick={() => {
              const next = view.data?.next_offset;
              if (typeof next === "number" && next > offset) changeList([...offsets, next]);
            }}>Далее</button>
        </div>}
      </section>
      <section className="rd-detail" aria-label="Разбор отката" tabIndex={-1} ref={detail}>
        {selected ? <>
          <div className="rd-navigation">
            <button type="button" className="gg-back" onClick={() => choose(undefined, true)}>‹ К списку</button>
            {outside && <span>Открытый откат вне текущего списка</span>}
            {outside && rows.length > 0 && <button type="button" onClick={() => choose(rows[0].id, true)}>К первому</button>}
            {detailData && !card.error && position >= 0 && rows.length > 1 && <div className="rd-steps">
              <button type="button" aria-label="Предыдущий откат" disabled={position === 0}
                onClick={() => choose(rows[position-1].id, Boolean(requested))}><Icon name="arrow" width={16} height={16} /></button>
              <span>{position + 1} из {rows.length}</span>
              <button type="button" aria-label="Следующий откат" disabled={position === rows.length-1}
                onClick={() => choose(rows[position+1].id, Boolean(requested))}><Icon name="arrow" width={16} height={16} /></button>
            </div>}
            {mobile && refreshButton}
          </div>
          {card.error && <ErrorState message={card.error} onRetry={() => void card.reload()} />}
          {!card.error && !detailData && <LoadingState label="Загружаем откат" />}
          {detailData && <ReplayCard key={selected} data={detailData} drafts={drafts} pin={() => setPinned(selected)} refresh={refresh} />}
        </> : <EmptyState title="Просмотр отката">Выберите запись из списка, чтобы открыть видео и логи игрока.</EmptyState>}
      </section>
    </div>
  </div>;
}
