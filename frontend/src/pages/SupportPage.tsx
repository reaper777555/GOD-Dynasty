import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type ClipboardEvent, type FormEvent } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { ImagePreview } from "../components/ImagePreview";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate, getErrorMessage } from "../lib";
import { createTaskSubmissionStore } from "./taskSubmissions";
import "./support.css";

const categories = {
  site: "Сайт или бот", access: "Доступ и роли", static_id: "Смена Static ID", feedback: "Обратная связь", other: "Другое",
} as const;
const statuses = {
  open: "Открытые", new: "Новая", in_progress: "В работе", waiting: "Ожидает участника", closed: "Закрыта", all: "Все",
} as const;
const statusTones = { new: "warning", in_progress: "success", waiting: "warning", closed: "neutral" } as const;
const actionLabels = {
  take: "Взять в работу", release: "Снять назначение", work: "Вернуть в работу", wait: "Ожидать ответ",
  close: "Закрыть обращение", reopen: "Открыть повторно", approve_static: "Подтвердить Static ID",
  decline_static: "Отклонить смену", approve_feedback: "Одобрить и начислить баллы", decline_feedback: "Отклонить обратную связь",
} as const;
const eventLabels = {
  take: "Агент взял обращение в работу", release: "Назначение снято", work: "Обращение снова в работе",
  wait: "Ожидаем ответ участника", close: "Обращение закрыто", reopen: "Обращение открыто повторно",
  approve_static: "Смена Static ID подтверждена", decline_static: "Смена Static ID отклонена",
  approve_feedback: "Обратная связь одобрена", decline_feedback: "Обратная связь отклонена",
} as const;

type StaffAction = keyof typeof actionLabels;
type Category = keyof typeof categories;
type Ticket = {
  id: string; title: string; category: Category; status: keyof typeof statusTones; updated_at: string; created_at: string;
  author_id: string; assignee_id: string | null; version: number; static_decision: "approved" | "declined" | null;
  feedback_decision?: "approved" | "declined" | null;
  feedback_role_status?: "pending" | "granted" | "ineligible" | null;
  current_static_id: string | null; proposed_static_id: string | null;
};
type Message = {
  id: number; author_id: string | null; side: "member" | "agent" | "system"; kind: StaffAction | "reply";
  body: string | null; created_at: string; has_attachment: boolean;
};
type Queue = { tickets: Ticket[]; next_offset: number | null; static_only?: boolean };
type Conversation = {
  ticket: Ticket; messages: Message[]; before: number | null; can_approve_static: boolean; can_decide_feedback?: boolean;
};
type StaffActionRequest = { payload: { action: StaffAction; version: number; reason?: string }; key: string };
type Submission<T> = { outcome: "saved"; value: T } | { outcome: "uncertain" | "rejected" | "busy" };
type TicketDraft = { category: Category; data: FormData };
const submissionTimeoutMs = 30_000;
const isUnconfirmedSubmission = (failure: unknown) =>
  !(failure instanceof ApiError) || failure.status >= 500 || [408, 425, 429].includes(failure.status);
const ticketCreations = createTaskSubmissionStore<TicketDraft, string>({
  namespace: "support",
  isUncertain: isUnconfirmedSubmission,
});
const ticketIdPattern = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;

const number = (id: string) => `№ ${id.slice(0, 8).toUpperCase()}`;
const requiresReason = (action: StaffAction) => action === "close" || action === "approve_static" ||
  action === "decline_static" || action === "approve_feedback" || action === "decline_feedback";
const feedbackReward = "10 баллов";
const feedbackRoleMessages = {
  pending: { label: "Ожидает выдачи", tone: "warning" },
  granted: { label: "Выдана", tone: "success" },
  ineligible: { label: "Не выдана", tone: "neutral" },
} as const;

function useSubmission() {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const retry = useRef<{ path: string; fingerprint: string; key: string } | null>(null);
  const sending = useRef(false);

  async function submit<T>(path: string, fingerprint: string, payload: FormData | string,
    idempotencyKey?: string): Promise<Submission<T>> {
    if (sending.current) return { outcome: "busy" };
    sending.current = true;
    setPending(true);
    setError(null);
    const previous = retry.current;
    const key = idempotencyKey ?? (previous?.path === path && previous.fingerprint === fingerprint
      ? previous.key : crypto.randomUUID());
    if (!idempotencyKey) retry.current = { path, fingerprint, key };
    try {
      const value = await apiRequest<T>(path, {
        method: "POST", body: payload, headers: { "Idempotency-Key": key }, signal: AbortSignal.timeout(submissionTimeoutMs),
      });
      if (!idempotencyKey) retry.current = null;
      return { outcome: "saved", value };
    } catch (failure) {
      const rejected = !isUnconfirmedSubmission(failure);
      if (rejected && !idempotencyKey) retry.current = null;
      setError(failure instanceof DOMException && failure.name === "TimeoutError"
        ? "Сайт не успел подтвердить действие."
        : getErrorMessage(failure));
      return { outcome: rejected ? "rejected" : "uncertain" };
    } finally {
      sending.current = false;
      setPending(false);
    }
  }

  return { pending, error, submit };
}

function requestData(form: HTMLFormElement, image: File | null) {
  const data = new FormData(form);
  if (image) data.set("image", image);
  if (!data.get("proposed_static_id")) data.delete("proposed_static_id");
  return data;
}

function requestFingerprint(data: FormData) {
  return JSON.stringify(Array.from(data, ([key, value]) => [key, typeof value === "string" ? value : [value.name, value.size, value.lastModified]]));
}

const screenshotTypes = ["image/png", "image/jpeg", "image/webp"];
const maxScreenshotSize = 4 * 1024 * 1024;

function useScreenshotAttachment(disabled: boolean) {
  const [file, setFile] = useState<File | null>(null);
  const [error, setError] = useState("");

  function choose(candidate: File) {
    if (disabled) return;
    if (!candidate.size || !screenshotTypes.includes(candidate.type)) {
      setError("Подойдёт изображение в формате PNG, JPEG или WebP.");
    } else if (candidate.size > maxScreenshotSize) {
      setError("Размер скриншота должен быть до 4 МБ.");
    } else {
      setFile(candidate);
      setError("");
    }
  }

  function paste(event: ClipboardEvent<HTMLElement>) {
    if (disabled) return;
    const clipboard = event.clipboardData;
    const image = Array.from(clipboard.files ?? []).find(file => file.type.startsWith("image/")) ??
      Array.from(clipboard.items ?? []).find(item => item.kind === "file" && item.type.startsWith("image/"))?.getAsFile();
    if (!image) return;
    event.preventDefault();
    choose(image);
  }

  function clear() {
    setFile(null);
    setError("");
  }

  return { file, error, disabled, choose, paste, clear };
}

function ImageField({ attachment, retainedImage }: {
  attachment: ReturnType<typeof useScreenshotAttachment>; retainedImage?: File;
}) {
  const { disabled, choose, clear, error } = attachment;
  const file = retainedImage ?? attachment.file;
  const [preview, setPreview] = useState<{ file: File; url: string } | null>(null);
  const [dragging, setDragging] = useState(false);

  useEffect(() => {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = () => {
      if (typeof reader.result === "string") setPreview({ file, url: reader.result });
    };
    reader.readAsDataURL(file);
    return () => {
      reader.onload = null;
      if (reader.readyState === FileReader.LOADING) reader.abort();
    };
  }, [file]);

  return <div className={`support-attachment${dragging && !disabled ? " support-attachment--dragging" : ""}`}
    onDragOver={(event) => {
      if (!event.dataTransfer.types.includes("Files")) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = disabled ? "none" : "copy";
      if (!disabled) setDragging(true);
    }}
    onDragLeave={(event) => {
      if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) setDragging(false);
    }}
    onDrop={(event) => {
      if (!event.dataTransfer.files.length) return;
      event.preventDefault();
      setDragging(false);
      choose(event.dataTransfer.files[0]);
    }}>
    <div className="support-attachment__main">
      {preview && preview.file === file
        ? <img className="support-attachment__preview" src={preview.url} alt="Предпросмотр скриншота" />
        : <span className="support-attachment__icon"><Icon name="upload" width="20" height="20" /></span>}
      <div className="support-attachment__text">
        <strong>{file ? file.name : "Скриншот"}</strong>
        {retainedImage ? <small>Сохранён для повтора: {retainedImage.name}</small> : file
          ? <small>Прикреплён к сообщению</small>
          : <><small>Вставьте <kbd>Ctrl</kbd> + <kbd>V</kbd> или перетащите файл</small>
            <small>PNG, JPEG или WebP · до 4 МБ</small></>}
      </div>
      <div className="support-attachment__controls">
        <label className="support-attachment__picker">
          {file ? "Заменить" : "Выбрать файл"}
          <input type="file" aria-label="Скриншот" accept={screenshotTypes.join(",")} disabled={disabled}
            onChange={(event) => {
              const picked = event.currentTarget.files?.[0];
              if (picked) choose(picked);
              event.currentTarget.value = "";
            }} />
        </label>
        {file && !disabled ? <Button type="button" variant="quiet" onClick={clear}>Удалить</Button> : null}
      </div>
    </div>
    {error ? <p className="support-attachment__error" role="alert">{error}</p> : null}
  </div>;
}

function TicketStatus({ ticket }: { ticket: Ticket }) {
  if (ticket.category === "feedback") {
    if (ticket.feedback_decision === "approved") return <StatusMark label="Одобрено" tone="success" />;
    if (ticket.feedback_decision === "declined") return <StatusMark label="Отклонено" tone="neutral" />;
    if (ticket.status === "new") return <StatusMark label="На рассмотрении" tone="warning" />;
  }
  return <StatusMark label={statuses[ticket.status]} tone={statusTones[ticket.status]} />;
}

function NewTicket({ api, scope, attempt, initialCategory, staticOnly = false, canSendFeedback, onCancel, onCreated }: {
  api: string; scope: string; attempt: ReturnType<typeof ticketCreations.get>; initialCategory: Category;
  staticOnly?: boolean; canSendFeedback: boolean; onCancel: () => void; onCreated: (id: string) => void;
}) {
  const previous = attempt?.state === "confirmed" ? null : attempt?.payload;
  const [selectedCategory, setCategory] = useState<Category>(previous?.category ?? initialCategory);
  const category = staticOnly ? "static_id" : (!canSendFeedback && selectedCategory === "feedback" ? "site" : selectedCategory);
  const heading = useRef<HTMLHeadingElement>(null);
  const mounted = useRef(false);
  const [error, setError] = useState<string | null>(null);
  const [checkedKey, setCheckedKey] = useState<string | null>(null);
  const pending = attempt?.state === "sending";
  const checking = attempt?.state === "checking";
  const recoverable = attempt?.state === "recoverable";
  const canRestore = recoverable && attempt.key === checkedKey;
  const inMemoryRetry = attempt?.state === "unconfirmed";
  const retry = inMemoryRetry || canRestore;
  const locked = Boolean(attempt && !canRestore);
  const attachment = useScreenshotAttachment(locked);
  const unavailableDraft = previous?.category === "feedback" && !canSendFeedback;
  const retainedImage = previous?.data.get("image");
  const checkPrevious = useCallback(async (previousError?: string) => {
    setError(previousError ?? null);
    setCheckedKey(null);
    const failure = await ticketCreations.recover(scope, async key => {
      const receipt = await apiRequest<{ ok: true; ticket_id: string | null }>(`${api}/receipt`, {
        headers: { "Idempotency-Key": key }, cache: "no-store", signal: AbortSignal.timeout(10_000),
      });
      if (receipt?.ok === true && receipt.ticket_id === null) {
        if (mounted.current) setCheckedKey(key);
        return null;
      }
      if (receipt?.ok === true && typeof receipt.ticket_id === "string" && ticketIdPattern.test(receipt.ticket_id)) {
        return receipt.ticket_id;
      }
      throw new Error("Сайт пока не подтвердил статус обращения.");
    });
    if (failure && mounted.current) setError(getErrorMessage(failure.error));
  }, [api, scope]);
  useEffect(() => heading.current?.focus(), []);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    if (ticketCreations.get(scope)?.state === "recoverable") void checkPrevious();
  }, [checkPrevious, scope]);
  useEffect(() => {
    if (attempt?.state === "confirmed" && ticketCreations.consume(scope, attempt)) onCreated(attempt.result);
  }, [attempt, onCreated, scope]);

  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (unavailableDraft || locked && !retry) return;
    const draft = previous ?? { category, data: requestData(event.currentTarget, attachment.file) };
    setError(null);
    const failure = await ticketCreations.send(scope, draft, [], async submission => {
      const { category: submittedCategory, data } = submission.payload;
      const body = submittedCategory === "feedback" && !data.has("image") ? JSON.stringify({
        category: submittedCategory, title: String(data.get("title") ?? ""), body: String(data.get("body") ?? ""),
      }) : data;
      const result = await apiRequest<{ ticket_id: string }>(api, {
        method: "POST", body, headers: { "Idempotency-Key": submission.key },
        signal: AbortSignal.timeout(submissionTimeoutMs),
      });
      const id = result?.ticket_id;
      if (typeof id !== "string" || !ticketIdPattern.test(id)) {
        throw new Error("Не удалось подтвердить номер обращения.");
      }
      return id;
    });
    if (failure && mounted.current) {
      const message = getErrorMessage(failure.error);
      if (failure.uncertain && failure.error instanceof ApiError && failure.error.status === 409) {
        await checkPrevious(message);
      } else setError(message);
    }
  }

  return <section className={`support-panel support-new${category === "feedback" ? " support-new--feedback" : ""}`}
    aria-labelledby="support-new-title" onPaste={attachment.paste}>
    <header className="support-panel__head"><h2 id="support-new-title" ref={heading} tabIndex={-1}>
      {staticOnly ? "Исправить Static ID" : category === "feedback" ? "Оставить обратную связь" : "Новое обращение"}
    </h2></header>
    <form className="support-form" onSubmit={create} aria-busy={pending || checking}>
      {staticOnly ? <input type="hidden" name="category" value="static_id" /> : <label className="support-field">Категория
        <select name="category" value={category} disabled={locked} onChange={(event) => setCategory(event.target.value as Category)}>
          {Object.entries(categories).filter(([value]) => value !== "feedback" || canSendFeedback)
            .map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>}
      {category === "feedback" ? <div className="support-feedback-note">
        <span className="support-feedback-note__icon"><Icon name="file" width="20" height="20" /></span>
        <div>
          <p>Предложите улучшение сайта или бота. Если что-то мешает, расскажите, где это происходит.</p>
          <p>За одобренную идею начислим <strong>{feedbackReward}</strong> и выдадим роль в Discord.</p>
        </div>
      </div> : null}
      {category === "static_id" ? <label className="support-field">{staticOnly ? "Правильный Static ID" : "Новый Static ID"}
        <input name="proposed_static_id" inputMode="numeric" maxLength={16} placeholder="Например, 123456" required
          defaultValue={String(previous?.data.get("proposed_static_id") ?? "")} disabled={locked} />
        <small>{staticOnly ? "Возьми номер из списка персонажей Majestic. Ответ появится в этом обращении."
          : "Администрация сверит данные и обновит Static ID в нике."}</small>
      </label> : null}
      {staticOnly ? <input type="hidden" name="title" value="Исправление Static ID в заявке" />
        : <label className="support-field">Тема <input name="title" maxLength={100} required
          placeholder={category === "feedback" ? "Например, напоминания о сборах" : undefined}
          defaultValue={String(previous?.data.get("title") ?? "")} disabled={locked} /></label>}
      <label className="support-field">Описание <textarea name="body" rows={6} maxLength={4000} required
        defaultValue={String(previous?.data.get("body") ?? "")} disabled={locked}
        placeholder={staticOnly ? "Напиши, какой номер был указан в заявке и где допущена ошибка"
          : category === "feedback" ? "Что изменить и как это должно работать?" : undefined} /></label>
      <ImageField attachment={attachment} retainedImage={retainedImage instanceof File ? retainedImage : undefined} />
      {error ? <Notice tone="error">{error}</Notice> : null}
      {unavailableDraft ? <Notice tone="warning">Для отправки обратной связи нужна роль FQ.</Notice> : null}
      {checking ? <LoadingState label="Проверяем отправку обращения" /> : null}
      {inMemoryRetry ? <Notice tone="warning">Отправка пока не подтверждена. Можно проверить результат или повторить отправку с сохранёнными данными.</Notice> : null}
      {recoverable ? <Notice tone="warning">{canRestore
        ? "Отправка пока не подтверждена. Для повтора введите те же данные и при необходимости приложите тот же скриншот."
        : "Отправка пока не подтверждена. Проверьте результат отправки."}</Notice> : null}
      <div className="support-actions">
        <Button type="submit" disabled={unavailableDraft || (locked && !inMemoryRetry) || checking}>
          {pending ? "Отправляем…" : checking ? "Проверяем…" : inMemoryRetry || recoverable ? "Повторить отправку"
            : category === "feedback" ? "Отправить обратную связь" : "Отправить обращение"}
        </Button>
        {inMemoryRetry || recoverable ? <Button type="button" variant="secondary" onClick={() => void checkPrevious()}>Проверить отправку</Button> : null}
        {!attempt ? <Button type="button" variant="secondary" onClick={onCancel}>Отмена</Button> : null}
      </div>
    </form>
  </section>;
}

function TicketConversation({ api, id, staff, staticOnly, onChange }: {
  api: string; id: string; staff: boolean; staticOnly: boolean; onChange: () => void;
}) {
  const { me } = useAuth();
  const url = `${api}/${id}`;
  const resource = useResource<Conversation>(url, undefined, { pollIntervalMs: 12000 });
  const { pending, error, submit } = useSubmission();
  const attachment = useScreenshotAttachment(pending);
  const [older, setOlder] = useState<Message[]>([]);
  const [before, setBefore] = useState<number | null | undefined>(undefined);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const [olderError, setOlderError] = useState<string | null>(null);
  const [actionToConfirm, setActionToConfirm] = useState<StaffAction | null>(null);
  const [reason, setReason] = useState("");
  const [retryAction, setRetryAction] = useState<StaffActionRequest | null>(null);
  const previousWindow = useRef<Message[]>([]);
  const latestWindow = resource.data?.messages;

  useEffect(() => {
    if (!latestWindow?.length) return;
    if (before !== undefined) {
      const pastWindow = previousWindow.current.filter((message) => message.id < latestWindow[0].id);
      if (pastWindow.length) setOlder((previous) => [...previous, ...pastWindow]);
    }
    previousWindow.current = latestWindow;
  }, [before, latestWindow]);

  if (resource.error && !resource.data) return <ErrorState message={resource.error} onRetry={resource.reload} />;
  if (!resource.data) return <LoadingState label="Открываем обращение" />;
  const { ticket, messages, can_approve_static, can_decide_feedback } = resource.data;
  if (staticOnly && ticket.category !== "static_id") return <Notice tone="error">Обращение недоступно.</Notice>;
  const managesIdentity = can_approve_static && me?.permissions.support_identity_admin !== false;
  const isFeedback = ticket.category === "feedback";
  const managesFeedback = isFeedback && can_decide_feedback === true;
  const managesAssignment = managesIdentity || managesFeedback;
  const oldest = before === undefined ? resource.data.before : before;
  const timeline = Array.from(new Map([...older, ...messages].map((message) => [message.id, message])).values())
    .sort((a, b) => a.id - b.id);
  const decisionPending = ticket.category === "static_id" && ticket.static_decision === null;

  async function earlier() {
    if (!oldest || loadingOlder) return;
    setLoadingOlder(true);
    setOlderError(null);
    try {
      const result = await apiRequest<Conversation>(`${url}?before=${oldest}`);
      setOlder((previous) => [...result.messages, ...previous]);
      setBefore(result.before);
    } catch (failure) {
      setOlderError(getErrorMessage(failure));
    } finally {
      setLoadingOlder(false);
    }
  }

  async function reply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const data = requestData(form, attachment.file);
    const result = await submit(`${url}/messages`, requestFingerprint(data), data);
    if (result.outcome === "saved") {
      form.reset();
      attachment.clear();
      void resource.reload();
      onChange();
    }
  }

  async function sendAction(request: StaffActionRequest) {
    const body = JSON.stringify(request.payload);
    const result = await submit(`${url}/actions`, body, body, request.key);
    if (result.outcome === "busy") return;
    setRetryAction(result.outcome === "uncertain" ? request : null);
    if (result.outcome === "saved") {
      setActionToConfirm(null);
      setReason("");
      onChange();
    }
    void resource.reload();
  }

  function runAction(action: StaffAction, comment?: string) {
    const actionReason = comment || undefined;
    if (retryAction?.payload.action === action && retryAction.payload.reason === actionReason) {
      return sendAction(retryAction);
    }
    return sendAction({ key: crypto.randomUUID(), payload: {
      action, version: ticket.version, ...(actionReason ? { reason: actionReason } : {}),
    } });
  }

  function chooseAction(action: StaffAction) {
    if (requiresReason(action)) {
      setActionToConfirm(action);
      setReason("");
    } else void runAction(action);
  }

  const tools: StaffAction[] = [];
  if (staff && ticket.status !== "closed") {
    if (!ticket.assignee_id || (managesAssignment && ticket.assignee_id !== me?.user.id)) tools.push("take");
    if (ticket.assignee_id && (ticket.assignee_id === me?.user.id || managesAssignment)) tools.push("release");
    if (ticket.status === "waiting") tools.push("work");
    if (ticket.status !== "waiting") tools.push("wait");
    if (!decisionPending && !isFeedback) tools.push("close");
    if (decisionPending && managesIdentity) tools.push("approve_static", "decline_static");
    if (managesFeedback && !ticket.feedback_decision) tools.push("approve_feedback", "decline_feedback");
  }
  if (staff && ticket.status === "closed" && ticket.static_decision === null && !isFeedback) tools.push("reopen");

  const roleStatus = ticket.feedback_role_status && feedbackRoleMessages[ticket.feedback_role_status];

  return <section className="support-panel support-conversation" aria-labelledby="support-timeline-title">
    <header className="support-panel__head support-conversation__head">
      <div>
        <div className="support-meta"><span>{number(ticket.id)}</span><span>{categories[ticket.category]}</span></div>
        <h2 id="support-timeline-title">{ticket.title}</h2>
      </div>
      <TicketStatus ticket={ticket} />
    </header>
    {staff || ticket.proposed_static_id ? <dl className="support-facts">
      {staff ? <>
        <div><dt>Автор</dt><dd><a href={`https://discord.com/users/${ticket.author_id}`} rel="noreferrer" target="_blank">{ticket.author_id}</a></dd></div>
        <div><dt>Исполнитель</dt><dd>{ticket.assignee_id === me?.user.id ? "Вы" : ticket.assignee_id || "Не назначен"}</dd></div>
      </> : null}
      {staff && decisionPending ? <div><dt>Текущий Static ID при подаче</dt><dd>{ticket.current_static_id ? `#${ticket.current_static_id}` : "Не закреплён"}</dd></div> : null}
      {ticket.proposed_static_id ? <div><dt>Запрошенный Static ID</dt><dd>#{ticket.proposed_static_id}</dd></div> : null}
    </dl> : null}
    {isFeedback && ticket.feedback_decision === "approved" ? <dl className="support-facts support-feedback-result">
      <div><dt>Начисление</dt><dd><strong>+{feedbackReward}</strong><p>На общий счёт и баланс для бонусов</p></dd></div>
      {roleStatus ? <div><dt>Роль в Discord</dt><dd><StatusMark {...roleStatus} />
        {ticket.feedback_role_status === "ineligible" ? <p>Для выдачи нужна роль семьи FQ.</p> : null}
      </dd></div> : null}
    </dl> : null}
    {tools.length ? <div className="support-actions support-toolbar" aria-label="Управление обращением">
      {tools.map((action) => <Button key={action} type="button"
        variant={action === "take" || action === "approve_static" || action === "approve_feedback" ? "primary" : "secondary"}
        disabled={pending} onClick={() => chooseAction(action)}>{actionLabels[action]}</Button>)}
    </div> : null}
    {actionToConfirm && tools.includes(actionToConfirm) ? <form className="support-form support-confirm" onSubmit={(event) => { event.preventDefault(); void runAction(actionToConfirm, reason); }}>
      {actionToConfirm === "approve_feedback" ? <p className="support-confirm__description">
        Обращение закроется, автор получит {feedbackReward}. Роль в Discord выдаст бот.
      </p> : null}
      {actionToConfirm === "decline_feedback" ? <p className="support-confirm__description">
        Обращение закроется. Автор увидит решение и причину в истории.
      </p> : null}
      <label className="support-field">Причина решения
        <textarea rows={3} maxLength={1500} value={reason} onChange={(event) => setReason(event.target.value)} required />
      </label>
      <div className="support-actions">
        <Button type="submit" disabled={pending}>{actionLabels[actionToConfirm]}</Button>
        <Button type="button" variant="secondary" disabled={pending} onClick={() => setActionToConfirm(null)}>Отмена</Button>
      </div>
    </form> : null}
    <ol className="support-timeline" aria-label="История обращения">
      {oldest ? <li className="support-timeline__earlier"><Button type="button" variant="quiet" disabled={loadingOlder} onClick={() => void earlier()}>
        {loadingOlder ? "Загружаем…" : "Показать ранние сообщения"}
      </Button>{olderError ? <Notice tone="error">{olderError}</Notice> : null}</li> : null}
      {timeline.map((message) => <li key={message.id} className={`support-message support-message--${message.side}`}>
        <div className="support-message__byline">
          <strong>{message.side === "system" && message.kind !== "reply" ? eventLabels[message.kind]
            : message.side === "agent" ? "Поддержка" : staff ? "Участник" : "Вы"}</strong>
          <time dateTime={message.created_at}>{formatDate(message.created_at, true)}</time>
        </div>
        {message.body ? <p>{message.body}</p> : null}
        {message.has_attachment ? <div className="support-image"><ImagePreview src={`${url}/attachments/${message.id}`} alt="Скриншот в обращении" fallback="Скриншот недоступен" /></div> : null}
      </li>)}
    </ol>
    {error || retryAction ? <div className="support-reply-error">
      {error ? <Notice tone="error">{error}</Notice> : null}
      {retryAction ? <Notice tone="warning">
        <p>Не удалось подтвердить действие «{actionLabels[retryAction.payload.action]}».</p>
        <Button type="button" variant="secondary" disabled={pending} onClick={() => void sendAction(retryAction)}>
          Повторить действие
        </Button>
      </Notice> : null}
    </div> : null}
    {ticket.status !== "closed" ? <form className="support-form support-reply" onSubmit={reply} onPaste={attachment.paste}>
      <label className="support-field">{staff ? "Ответ участнику" : "Дополнить обращение"}
        <textarea name="body" rows={4} maxLength={4000} required />
      </label>
      <ImageField attachment={attachment} />
      <div className="support-actions support-reply__actions">
        <Button type="submit" disabled={pending}>{pending ? "Отправляем…" : "Отправить ответ"}</Button>
      </div>
    </form> : null}
  </section>;
}

function SupportWorkspace({ staff, candidate = false, userId, canSendFeedback = false }: {
  staff: boolean; candidate?: boolean; userId?: string; canSendFeedback?: boolean;
}) {
  const api = staff ? "/api/staff/support" : "/api/me/support";
  const page = staff ? "/staff/support" : "/dashboard/support";
  const { ticketId } = useParams();
  const navigate = useNavigate();
  const [filters, setFilters] = useSearchParams();
  const [creating, setCreating] = useState(false);
  const [numberFilter, setNumberFilter] = useState(filters.get("number") || "");
  const offset = Number(filters.get("offset")) || 0;
  const requestedCategory = filters.get("category");
  const fromIdentity = !staff && !ticketId && requestedCategory === "static_id";
  const feedbackView = requestedCategory === "feedback" && (staff || (canSendFeedback && !candidate));
  const fromFeedback = !staff && !ticketId && feedbackView;
  const defaultStatus = !staff && feedbackView ? "all" : "open";
  const queueFilters = new URLSearchParams(filters);
  if (!feedbackView && (!staff || !requestedCategory || !Object.hasOwn(categories, requestedCategory))) {
    queueFilters.delete("category");
  }
  if (defaultStatus === "all" && !queueFilters.has("status")) queueFilters.set("status", "all");
  if (candidate) {
    queueFilters.delete("assignee");
    queueFilters.delete("number");
  }
  const suffix = queueFilters.size ? `?${queueFilters}` : "";
  const queue = useResource<Queue>(`${api}${suffix}`, undefined, { pollIntervalMs: 15000 });
  const staticOnly = !staff && (candidate || queue.data?.static_only === true);
  const creationScope = !staff && userId ? userId : null;
  const attempt = useSyncExternalStore(ticketCreations.subscribe, () => creationScope ? ticketCreations.get(creationScope) : null);
  const tickets = queue.data?.tickets.filter(ticket => !staticOnly || ticket.category === "static_id") ?? [];
  const openIdentityId = fromIdentity && !attempt ? queue.data?.tickets.find(ticket =>
    ticket.category === "static_id" && ticket.status !== "closed")?.id : undefined;
  const showCreate = !openIdentityId && (creating || (!ticketId && Boolean(attempt))
    || ((fromIdentity || (fromFeedback && !staticOnly)) && Boolean(queue.data)));

  useEffect(() => {
    if (openIdentityId) void navigate(`${page}/${openIdentityId}${suffix}`, { replace: true });
  }, [navigate, openIdentityId, page, suffix]);

  function filter(key: string, value: string) {
    const next = new URLSearchParams(filters);
    if (key !== "offset") next.delete("offset");
    if (value && value !== "0") next.set(key, value);
    else next.delete(key);
    if (staff && key === "category" && ticketId) navigate(next.size ? `${page}?${next}` : page);
    else setFilters(next);
  }

  const openTicket = (id: string) => {
    setCreating(false);
    navigate(`${page}/${id}${suffix}`);
  };

  function cancelCreate() {
    setCreating(false);
    if (fromIdentity || fromFeedback) {
      const next = new URLSearchParams(filters);
      next.delete("category");
      next.delete("offset");
      setFilters(next, { replace: true });
    }
  }

  return <div className="support-page">
    <PageTitle title={staff ? "Очередь поддержки" : staticOnly ? "Исправление Static ID" : feedbackView
      ? "Обратная связь GOD" : "Техническая поддержка"}
      actions={staff && !feedbackView ? <Link to={page + "?category=feedback"} className="button button--secondary">
        Обратная связь
      </Link> : creationScope ? staticOnly
        ? <Link to={page + "?category=static_id"} className="button button--primary">Исправить Static ID</Link>
        : <div className="support-actions">
          {canSendFeedback && !attempt ? <Link to={feedbackView ? page : page + "?category=feedback"} className="button button--secondary">
            {feedbackView ? "Все обращения" : "Оставить обратную связь"}
          </Link> : null}
          <Button type="button" onClick={() => setCreating(true)} disabled={showCreate}>
            {attempt ? "Продолжить обращение" : feedbackView ? "Новое предложение" : "Новое обращение"}
          </Button>
        </div> : undefined} />
    <div className="support-columns">
      <section className="support-panel support-list" aria-labelledby="support-list-title">
        <header className="support-panel__head"><h2 id="support-list-title">
          {staff ? "Обращения" : feedbackView && !staticOnly ? "Моя обратная связь" : "Мои обращения"}
        </h2></header>
        <div className="support-filters">
          <label className="support-field">Статус
            <select value={filters.get("status") || defaultStatus} onChange={(event) => filter("status", event.target.value)}>
              {Object.entries(statuses).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
            </select>
          </label>
          {staff ? <>
            <label className="support-field">Категория
              <select value={queueFilters.get("category") || ""} onChange={(event) => filter("category", event.target.value)}>
                <option value="">Все категории</option>
                {Object.entries(categories).map(([value, label]) => <option value={value} key={value}>{label}</option>)}
              </select>
            </label>
            <label className="support-field">Исполнитель
              <select value={filters.get("assignee") || "all"} onChange={(event) => filter("assignee", event.target.value)}>
                <option value="all">Все</option><option value="mine">Мои</option><option value="unassigned">Без исполнителя</option>
              </select>
            </label>
            <form className="support-number" onSubmit={(event) => { event.preventDefault(); filter("number", numberFilter.trim()); }}>
              <label className="support-field">Номер обращения
                <input value={numberFilter} maxLength={37} onChange={(event) => setNumberFilter(event.target.value)} />
              </label>
              <button className="button button--secondary" type="submit" aria-label="Найти обращение"><Icon name="search" width="18" height="18" /></button>
            </form>
          </> : null}
        </div>
        {queue.error ? <ErrorState message={queue.error} onRetry={queue.reload} /> : queue.data ? <>
          {tickets.length ? <ul className="support-queue">
            {tickets.map((ticket) => <li key={ticket.id}>
              <Link to={`${page}/${ticket.id}${suffix}`} onClick={() => setCreating(false)} aria-current={ticketId === ticket.id && !showCreate ? "page" : undefined}>
                <div className="support-queue__top"><span>{number(ticket.id)}</span><TicketStatus ticket={ticket} /></div>
                <strong>{ticket.title}</strong>
                <div className="support-queue__meta"><span>{categories[ticket.category]}</span><time dateTime={ticket.updated_at}>{formatDate(ticket.updated_at, true)}</time></div>
              </Link>
            </li>)}
          </ul> : <EmptyState title="Обращений нет">{staff ? "Очередь пуста по выбранным фильтрам." : "Здесь будут ваши обращения и ответы команды."}</EmptyState>}
          {offset || queue.data.next_offset !== null ? <div className="support-actions support-pagination">
            {offset > 0 ? <Button type="button" variant="quiet" onClick={() => filter("offset", String(Math.max(0, offset - 30)))}>Назад</Button> : null}
            {queue.data.next_offset !== null ? <Button type="button" variant="quiet" onClick={() => filter("offset", String(queue.data!.next_offset))}>Дальше</Button> : null}
          </div> : null}
        </> : <LoadingState label="Загружаем обращения" />}
      </section>
      {showCreate && creationScope ? <NewTicket key={fromIdentity || staticOnly ? "static_id" : feedbackView ? "feedback" : "new"} api={api}
        scope={creationScope} attempt={attempt} staticOnly={staticOnly}
        canSendFeedback={canSendFeedback && !staticOnly}
        initialCategory={fromIdentity || staticOnly ? "static_id" : feedbackView ? "feedback" : "site"}
        onCancel={cancelCreate} onCreated={(id) => { void queue.reload(); openTicket(id); }} />
        : ticketId ? <TicketConversation key={ticketId} api={api} id={ticketId} staff={staff} staticOnly={staticOnly}
          onChange={() => void queue.reload()} />
          : (fromIdentity || fromFeedback) && queue.loading ? <section className="support-panel"><LoadingState label="Загружаем обращения" /></section>
          : <section className="support-panel support-placeholder">
            <EmptyState title={staff ? "Выберите обращение" : "Нужна помощь?"}>
              {staff ? "Откройте обращение из очереди, чтобы назначить агента или ответить."
                : staticOnly ? "Открой своё обращение или укажи правильный Static ID из списка персонажей Majestic."
                  : "Откройте свою заявку или создайте обращение по сайту, ролям и Static ID."}
            </EmptyState>
          </section>}
    </div>
  </div>;
}

export function MemberSupportPage() {
  const { me } = useAuth();
  return <SupportWorkspace key={me?.user.id} userId={me?.user.id} staff={false}
    canSendFeedback={me?.permissions.giveaways_member === true}
    candidate={Boolean(me?.permissions.support_static_only && !me.permissions.member && !me.permissions.staff)} />;
}

export function StaffSupportPage() {
  const { me } = useAuth();
  if (!me?.permissions.tech_support_agent && !me?.permissions.leadership && !me?.permissions.superadmin) {
    return <Notice tone="error">Очередь обращений доступна агентам технической поддержки.</Notice>;
  }
  return <SupportWorkspace staff />;
}
