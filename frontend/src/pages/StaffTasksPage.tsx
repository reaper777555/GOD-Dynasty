import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type ChangeEvent, type FormEvent, type ReactNode } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { Icon } from "../components/icons";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, TableScroll } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate, getErrorMessage } from "../lib";
import { TaskDiscussion } from "./TaskDiscussion";
import { readTaskNotes, TASK_NOTES_MAX_TASKS } from "./taskNotes";
import { TaskScreenshots, useTaskMutationKey, useTaskScreenshots } from "./TaskScreenshots";
import { createTaskSubmissionStore, isUncertainTaskRequest, taskSubmissionRequest, type TaskSubmissionRequest } from "./taskSubmissions";
import { TaskWork } from "./TaskWork";
import "./staff-tasks.css";

const boardPath = "/staff/tasks";
const apiPath = "/api/staff/tasks";
const titleLimit = 140;
const descriptionLimit = 12_000;
const statuses = {
  todo: "К выполнению",
  in_progress: "В работе",
  review: "На проверке",
  done: "Готово",
} as const;
const priorities = {
  low: "Низкий",
  normal: "Обычный",
  high: "Высокий",
  urgent: "Срочный",
} as const;

interface TaskFields {
  title: string;
  description: string;
  status: keyof typeof statuses;
  priority: keyof typeof priorities;
  assignee_user_id: string | null;
  due_date: string | null;
}

interface Task extends TaskFields {
  id: string;
  assignee_name: string | null;
  updated_at: string;
  version: number;
}

type Assignee = { user_id: string; display_name: string };
type TaskField = keyof TaskFields;
type TaskFilters = { status: string; priority: string; assignee: string; q: string };
type TaskPage = { tasks: Task[]; next_offset: number | null };
type HistoryEvent = {
  id: string | number;
  actor_user_id: string;
  actor_name: string | null;
  action: "created" | "updated";
  changes: Partial<Record<TaskField | "assignee_name" | "criteria", { before: string | null; after: string | null }>> &
    { checklist?: { before: { done: boolean }[]; after: { done: boolean }[] } };
  created_at: string;
};

const initialFilters: TaskFilters = { status: "", priority: "", assignee: "", q: "" };
const taskFields: TaskFields = {
  title: "", description: "", status: "todo", priority: "normal", assignee_user_id: null, due_date: null,
};
const fieldLabels: Record<TaskField, string> = {
  title: "Название",
  description: "Описание",
  status: "Статус",
  priority: "Приоритет",
  assignee_user_id: "Исполнитель",
  due_date: "Срок",
};
const fieldNames = Object.keys(taskFields) as TaskField[];
const refreshOptions = { pollIntervalMs: 15_000, connectedPollIntervalMs: 90_000 };
const taskIdPattern = /^[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
const taskCreation = createTaskSubmissionStore<TaskFields, string>({ namespace: "create" });

async function loadSubmittedTasks(key: string) {
  const receipt = await apiRequest<{ task_ids: string[] }>(apiPath + "/submission", {
    headers: { "Idempotency-Key": key },
    signal: AbortSignal.timeout(8_000),
  });
  if (!Array.isArray(receipt?.task_ids) || receipt.task_ids.length > TASK_NOTES_MAX_TASKS ||
      receipt.task_ids.some(id => typeof id !== "string" || !taskIdPattern.test(id))) {
    throw new Error("Не удалось проверить результат сохранения задачи.");
  }
  return receipt.task_ids;
}

function isAccessError(error: unknown) {
  return error instanceof ApiError && (error.status === 401 || error.status === 403);
}

function formatDueDate(value: string | null) {
  return value ? value.split("-").reverse().join(".") : "—";
}

function todayInMoscow() {
  const parts = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Moscow", year: "numeric", month: "2-digit", day: "2-digit",
  }).formatToParts(new Date());
  const part = (type: Intl.DateTimeFormatPartTypes) => parts.find(item => item.type === type)?.value;
  return [part("year"), part("month"), part("day")].join("-");
}

function statusOptions() {
  return Object.entries(statuses).map(([value, label]) => <option key={value} value={value}>{label}</option>);
}

function priorityOptions() {
  return Object.entries(priorities).map(([value, label]) => <option key={value} value={value}>{label}</option>);
}

function Field({ name, children }: { name: string; children: ReactNode }) {
  return <label className="task-field"><span>{name}</span>{children}</label>;
}

function displayField(field: TaskField, value: string | null, assignees: ReadonlyMap<string, string>) {
  if (!value) return "—";
  if (field === "status") return statuses[value as Task["status"]] ?? value;
  if (field === "priority") return priorities[value as Task["priority"]] ?? value;
  if (field === "due_date") return formatDueDate(value);
  if (field === "assignee_user_id") return assignees.get(value) || "Участник команды";
  return value;
}

function TaskHistory({ id, assignees }: { id: string; assignees: ReadonlyMap<string, string> }) {
  const [pages, setPages] = useState<number[]>([]);
  const before = pages.at(-1);
  const history = useResource<{ events: HistoryEvent[]; next_before: number | null }>(
    apiPath + "/" + id + "/history" + (before === undefined ? "" : "?before=" + before), undefined, refreshOptions);
  if (history.error) return <ErrorState message={history.error} onRetry={() => void history.reload()} />;
  if (!history.data) return <LoadingState label="Загружаем историю" />;
  if (!history.data.events.length) return <p className="task-muted">Изменений пока нет.</p>;

  return <><ol className="task-history">
    {history.data.events.map(event => <li key={event.id}>
      <div className="task-history__heading">
        <strong>{event.actor_name || "Участник команды"}</strong>
        <time dateTime={event.created_at}>{formatDate(event.created_at, true)}</time>
      </div>
      <span>{event.action === "created" ? "Создание задачи" : "Изменение задачи"}</span>
      {event.action === "updated" ? <dl>
        {fieldNames.map(field => {
          const change = event.changes[field];
          const named = field === "assignee_user_id" ? event.changes.assignee_name : null;
          return change ? <div key={field}><dt>{fieldLabels[field]}</dt><dd>
            <span>{named?.before || displayField(field, change.before, assignees)}</span><span aria-hidden="true">→</span>
            <span>{named?.after || displayField(field, change.after, assignees)}</span>
          </dd></div> : null;
        })}
        {event.changes.criteria ? <div><dt>Критерии приёмки</dt><dd>
          <span>{event.changes.criteria.before || "—"}</span><span aria-hidden="true">→</span>
          <span>{event.changes.criteria.after || "—"}</span>
        </dd></div> : null}
        {event.changes.checklist ? <div><dt>Чек-лист</dt><dd>Отмечено {event.changes.checklist.after.filter(item => item.done).length}
          {" из "}{event.changes.checklist.after.length}</dd></div> : null}
      </dl> : null}
    </li>)}
  </ol>{pages.length || history.data.next_before != null ? <div className="task-actions">
    <Button type="button" variant="quiet" disabled={!pages.length}
      onClick={() => setPages(previous => previous.slice(0, -1))}>Новее</Button>
    <Button type="button" variant="quiet" disabled={history.data.next_before == null} onClick={() => {
      const next = history.data?.next_before;
      if (next != null) setPages(previous => [...previous, next]);
    }}>Раньше</Button>
  </div> : null}</>;
}

function TaskForm({ task, creation, recovery, onCheckCreation, reloadTask, currentUser, onSaved, onAccessError, onCancel }: {
  task?: Task;
  creation?: TaskSubmissionRequest<TaskFields> | null;
  recovery?: "checking" | "recoverable";
  onCheckCreation?: () => void;
  reloadTask: () => Promise<void>;
  currentUser: Assignee;
  onSaved?: (result: Task) => void;
  onAccessError: () => void;
  onCancel: () => void;
}) {
  const assigneeData = useResource<{ assignees: Assignee[] }>(apiPath + "/assignees", undefined, { live: false });
  const [draft, setDraft] = useState<TaskFields>(task ?? creation?.payload ?? taskFields);
  const [baseline, setBaseline] = useState(task);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const screenshots = useTaskScreenshots(creation?.files);
  const mutation = useTaskMutationKey();
  const mounted = useRef(false);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  const saving = pending || creation?.state === "sending" || recovery === "checking";
  const locked = saving || Boolean(creation);
  const dirty = fieldNames.some(field => draft[field] !== (baseline ?? taskFields)[field]);
  const newer = task && baseline && task.version !== baseline.version ? task : null;
  const conflictingFields = newer && baseline ? fieldNames.filter(field =>
    draft[field] !== baseline[field] && newer[field] !== baseline[field] && draft[field] !== newer[field]) : [];
  const availableAssignees = new Map((assigneeData.data?.assignees ?? []).map(assignee => [assignee.user_id, assignee.display_name]));
  availableAssignees.set(currentUser.user_id, currentUser.display_name);
  if (task?.assignee_user_id && !availableAssignees.has(task.assignee_user_id)) {
    availableAssignees.set(task.assignee_user_id, task.assignee_name || "Текущий исполнитель");
  }

  function change<K extends TaskField>(field: K, value: TaskFields[K]) {
    setDraft(previous => ({ ...previous, [field]: value }));
  }

  function rebase(keepChanges: boolean) {
    if (!newer || !baseline) return;
    const values = Object.fromEntries(fieldNames.map(field => [field,
      keepChanges && draft[field] !== baseline[field] ? draft[field] : newer[field],
    ])) as unknown as TaskFields;
    setDraft(values);
    setBaseline(newer);
    setError(null);
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving || newer) return;
    const effective = { ...draft, title: draft.title.trim(), description: draft.description.trim() };
    if (!baseline) {
      if (!effective.title) return;
      setError(null);
      const failure = await taskCreation.send(currentUser.user_id, effective, screenshots.files, async request => {
        const payload = JSON.stringify(request.payload);
        let body: string | FormData = payload;
        if (request.files.length) {
          body = new FormData();
          body.set("task", payload);
          for (const file of request.files) body.append("screenshots", file);
        }
        const response = await apiRequest<{ task: Task }>(apiPath, {
          method: "POST", headers: { "Idempotency-Key": request.key }, body,
        });
        const taskId = response?.task?.id;
        if (typeof taskId !== "string" || !taskIdPattern.test(taskId)) {
          throw new Error("Не удалось подтвердить создание задачи.");
        }
        return taskId;
      });
      if (failure && mounted.current) {
        if (isAccessError(failure.error)) onAccessError();
        else if (!failure.uncertain || (recovery === "recoverable" && !isUncertainTaskRequest(failure.error))) {
          setError(getErrorMessage(failure.error));
        }
      }
      return;
    }
    const updates = Object.fromEntries(fieldNames.filter(field => effective[field] !== baseline[field])
      .map(field => [field, effective[field]]));
    if (!effective.title || !Object.keys(updates).length) return;
    const body = JSON.stringify({ ...updates, version: baseline.version });
    setPending(true);
    setError(null);
    try {
      const response = await apiRequest<{ task: Task }>(apiPath + "/" + baseline.id, {
        method: "PATCH",
        headers: { "Idempotency-Key": mutation.keyFor(body) },
        body,
      });
      onSaved?.(response.task);
    } catch (requestError) {
      if (isAccessError(requestError)) {
        onAccessError();
        return;
      }
      setError(getErrorMessage(requestError));
      if (requestError instanceof ApiError && requestError.status === 409) await reloadTask();
    } finally {
      setPending(false);
    }
  }

  return <form onSubmit={save} aria-label={task ? "Редактирование задачи" : "Новая задача"} className="task-form"
    aria-busy={saving} onPaste={event => { if (!task && !locked) screenshots.onPaste(event); }}>
      <Field name="Название">
        <input required maxLength={titleLimit} value={draft.title} disabled={locked} onChange={(event) => change("title", event.target.value)} />
      </Field>
      <Field name="Описание">
        <textarea rows={8} maxLength={descriptionLimit} value={draft.description} disabled={locked} placeholder="Что должно измениться"
          onChange={(event) => change("description", event.target.value)} />
      </Field>
      <div className="task-form__grid">
        <Field name="Статус"><select value={draft.status} disabled={locked} onChange={(event) => change("status", event.target.value as Task["status"])}>{statusOptions()}</select></Field>
        <Field name="Приоритет"><select value={draft.priority} disabled={locked} onChange={(event) => change("priority", event.target.value as Task["priority"])}>{priorityOptions()}</select></Field>
        <Field name="Исполнитель"><select value={draft.assignee_user_id ?? ""} disabled={locked} onChange={(event) => change("assignee_user_id", event.target.value || null)}>
          <option value="">Без исполнителя</option>
          {[...availableAssignees].sort((left, right) => left[1].localeCompare(right[1], "ru")).map(([id, name]) =>
            <option key={id} value={id}>{id === currentUser.user_id ? name + " (я)" : name}</option>)}
        </select></Field>
        <Field name="Срок"><input type="date" value={draft.due_date ?? ""} disabled={locked} onChange={(event) => change("due_date", event.target.value || null)} /></Field>
      </div>
      {!task ? <TaskScreenshots input={screenshots} disabled={locked} /> : null}
      {assigneeData.error && !assigneeData.data ? <div className="task-form__hint">
        <span>Список исполнителей недоступен.</span>
        <Button type="button" variant="quiet" onClick={() => void assigneeData.reload()}>Повторить</Button>
      </div> : null}
      {error && !newer ? <Notice tone="error">{error}</Notice> : null}
      {creation?.state === "unconfirmed" ? <Notice tone="warning">
        Создание задачи пока не подтверждено. Повторить можно с теми же полями и скриншотами.
      </Notice> : null}
      {recovery === "checking" ? <LoadingState label="Проверяем, создалась ли задача" /> : null}
      {recovery === "recoverable" ? <Notice tone="warning">
        Создание задачи пока не подтверждено. Проверьте снова или введите те же данные и заново приложите скриншоты.
      </Notice> : null}
      {newer ? <Notice tone="warning">
        <div className="task-conflict">
          <strong>Задачу обновил другой участник.</strong>
          {conflictingFields.length ? <details>
            <summary>Посмотреть текущие значения полей, которые вы оба изменили</summary>
            <dl>{conflictingFields.map(field => <div key={field}>
              <dt>{fieldLabels[field]}</dt><dd>{displayField(field, newer[field], availableAssignees)}</dd>
            </div>)}</dl>
          </details> : null}
          <div className="task-actions">
            <Button type="button" variant="secondary" disabled={pending} onClick={() => rebase(false)}>Загрузить новую версию</Button>
            {dirty ? <Button type="button" variant="quiet" disabled={pending} onClick={() => rebase(true)}>Объединить с моим черновиком</Button> : null}
          </div>
        </div>
      </Notice> : null}
      <div className="task-actions">
        <Button type="submit" disabled={saving || Boolean(newer) || !draft.title.trim() || (Boolean(task) && !dirty)}>
          {recovery === "checking" ? "Проверяем…" : saving ? "Сохраняем…" : creation || recovery === "recoverable"
            ? "Повторить запрос" : task ? "Сохранить изменения" : "Создать задачу"}
        </Button>
        {onCheckCreation && (recovery === "recoverable" || creation?.state === "unconfirmed")
          ? <Button type="button" variant="secondary" onClick={onCheckCreation}>Проверить ещё раз</Button> : null}
        <Button type="button" variant="secondary" disabled={saving} onClick={onCancel}>{creation || recovery ? "Свернуть" : "Отмена"}</Button>
      </div>
  </form>;
}

function TaskBack() {
  return <Link to={boardPath} className="task-back"><Icon name="arrow" width="17" height="17" />К задачам</Link>;
}

function TaskWorkspace({ task, currentUser, reload, onAccessError, notice }: {
  task: Task;
  currentUser: Assignee;
  reload: () => Promise<void>;
  onAccessError: () => void;
  notice: string;
}) {
  const [editing, setEditing] = useState(false);
  const [localSaved, setLocalSaved] = useState<Task | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const visible = localSaved && localSaved.version > task.version ? localSaved : task;
  const taskUrl = apiPath + "/" + task.id;
  const assignees = visible.assignee_user_id && visible.assignee_name ?
    new Map([[visible.assignee_user_id, visible.assignee_name]]) : new Map<string, string>();
  return <section className="task-board task-workspace">
    <TaskBack />
    <PageTitle title={visible.title}
      actions={editing ? undefined : <Button type="button" variant="secondary" onClick={() => setEditing(true)}>Редактировать задачу</Button>} />
    {localSaved || notice ? <Notice tone="success">{localSaved ? "Изменения сохранены." : notice}</Notice> : null}
    <div className="task-workspace__grid">
      <div className="task-workspace__primary">
        <section className="task-work-panel" aria-labelledby="task-details-title">
          <header className="task-work-panel__heading"><h2 id="task-details-title">Детали задачи</h2></header>
          {editing ? <TaskForm task={visible} currentUser={currentUser} reloadTask={reload} onAccessError={onAccessError}
            onCancel={() => setEditing(false)} onSaved={value => { setLocalSaved(value); setEditing(false); void reload(); }} />
            : <div className="task-details">
              <dl>
                <div><dt>Статус</dt><dd><span className={"task-status task-status--" + visible.status}>{statuses[visible.status]}</span></dd></div>
                <div><dt>Приоритет</dt><dd><span className={"task-priority task-priority--" + visible.priority}>{priorities[visible.priority]}</span></dd></div>
                <div><dt>Исполнитель</dt><dd>{visible.assignee_name || "Без исполнителя"}</dd></div>
                <div><dt>Срок</dt><dd>{visible.due_date ? <time dateTime={visible.due_date}>{formatDueDate(visible.due_date)}</time> : "Не задан"}</dd></div>
              </dl>
              <div className="task-details__description">
                <h3>Описание</h3>
                <p className={visible.description ? "task-text" : "task-muted"}>{visible.description || "Описание пока не добавлено."}</p>
              </div>
            </div>}
        </section>
        <TaskWork taskUrl={taskUrl} onAccessError={onAccessError} />
        <section className="task-work-panel task-workspace__history">
          <header className="task-work-panel__heading">
            <h2>История изменений</h2>
            <Button type="button" variant="quiet" aria-expanded={showHistory} onClick={() => setShowHistory(!showHistory)}>
              {showHistory ? "Скрыть историю" : "Открыть историю"}
            </Button>
          </header>
          {showHistory ? <div className="task-history-panel"><TaskHistory id={task.id} assignees={assignees} /></div> : null}
        </section>
      </div>
      <TaskDiscussion taskUrl={taskUrl} userId={currentUser.user_id} onAccessError={onAccessError} />
    </div>
  </section>;
}

type TaskNote = Pick<TaskFields, "title" | "description">;
type TaskNoteDraft = TaskNote & { number: number; selected: boolean };
const taskImports = createTaskSubmissionStore<
  { tasks: TaskNote[]; drafts: TaskNoteDraft[] }, { count: number; remaining: TaskNoteDraft[]; restored?: boolean }
>({ namespace: "import" });
const taskPlural = new Intl.PluralRules("ru");

function importSummary(count: number) {
  const plural = taskPlural.select(count);
  if (plural === "one") return `Создана ${count} задача.`;
  if (plural === "few") return `Созданы ${count} задачи.`;
  return `Создано ${count} задач.`;
}

function useTaskImport(userId: string, open: boolean, onCreated: () => void, onAccessError: () => void) {
  const { refresh } = useAuth();
  const attempt = useSyncExternalStore(taskImports.subscribe, () => taskImports.get(userId));
  const request = taskSubmissionRequest(attempt);
  const [drafts, setDrafts] = useState<TaskNoteDraft[]>(() =>
    (attempt?.state === "confirmed" ? attempt.result.remaining : request?.payload.drafts) ?? []);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState("");
  const [created, setCreated] = useState(0);
  const [restored, setRestored] = useState(false);
  const readingFile = useRef(false);
  const mounted = useRef(false);
  const checkImport = useCallback(async () => {
    const draft = taskSubmissionRequest(taskImports.get(userId))?.payload;
    const failure = await taskImports.recover(userId, async key => {
      const ids = await loadSubmittedTasks(key);
      return ids.length ? { count: ids.length, remaining: draft?.drafts.filter(item => !item.selected) ?? [], restored: !draft } : null;
    });
    if (isAccessError(failure?.error)) void refresh();
  }, [refresh, userId]);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    if (open && taskImports.get(userId)?.state === "recoverable") void checkImport();
  }, [checkImport, open, userId]);
  useEffect(() => {
    if (attempt?.state !== "confirmed" || !taskImports.consume(userId, attempt)) return;
    setDrafts(attempt.result.remaining);
    setCreated(attempt.result.count);
    setRestored(attempt.result.restored === true);
    onCreated();
  }, [attempt, onCreated, userId]);
  const selected = drafts.filter(draft => draft.selected);
  const pending = request?.state === "sending";
  const retry = request?.state === "unconfirmed";
  const checking = attempt?.state === "checking";
  const recoverable = attempt?.state === "recoverable";
  const locked = reading || Boolean(attempt && !recoverable);

  function change(number: number, update: Partial<Omit<TaskNoteDraft, "number">>) {
    setDrafts(previous => previous.map(draft => draft.number === number ? { ...draft, ...update } : draft));
    setError("");
  }

  async function read(event: ChangeEvent<HTMLInputElement>) {
    const file = event.currentTarget.files?.[0];
    event.currentTarget.value = "";
    const currentAttempt = taskImports.get(userId);
    if (!file || readingFile.current || (currentAttempt && currentAttempt.state !== "recoverable")) return;
    readingFile.current = true;
    setReading(true);
    setError("");
    try {
      const notes = await readTaskNotes(file);
      if (!mounted.current) return;
      setDrafts(notes.map((note, index) => ({ ...note, number: index + 1, selected: index < TASK_NOTES_MAX_TASKS })));
      setCreated(0);
      setRestored(false);
    } catch (readError) {
      if (mounted.current) setError(getErrorMessage(readError));
    } finally {
      readingFile.current = false;
      if (mounted.current) setReading(false);
    }
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (readingFile.current || (locked && !retry) || selected.length === 0 || selected.length > TASK_NOTES_MAX_TASKS) return;
    const tasks = selected.map(({ title, description }) => ({ title: title.trim(), description: description.trim() }));
    const invalid = tasks.findIndex(({ title, description }) => !title || title.length > titleLimit || description.length > descriptionLimit);
    if (invalid >= 0) {
      const { title } = tasks[invalid];
      const guidance = !title ? "укажите название" : title.length > titleLimit ?
        `сократите название до ${titleLimit} символов` : `сократите описание до ${descriptionLimit} символов`;
      setError(`В задаче ${selected[invalid].number} ${guidance}.`);
      return;
    }
    setError("");
    const failure = await taskImports.send(userId, { tasks, drafts }, [], async submission => {
      const response = await apiRequest<{ tasks: Task[] }>(apiPath + "/import", {
        method: "POST",
        headers: { "Idempotency-Key": submission.key },
        body: JSON.stringify({ tasks: submission.payload.tasks }),
      });
      if (!Array.isArray(response?.tasks) || response.tasks.length !== submission.payload.tasks.length) {
        throw new Error("Не удалось подтвердить количество созданных задач.");
      }
      return { count: response.tasks.length, remaining: submission.payload.drafts.filter(draft => !draft.selected) };
    });
    if (failure && mounted.current) {
      if (isAccessError(failure.error)) onAccessError();
      else if (!failure.uncertain || (recoverable && !isUncertainTaskRequest(failure.error))) {
        setError(getErrorMessage(failure.error));
      }
    }
  }

  return { drafts, selected, reading, error, created, restored, pending, retry, checking, recoverable, locked,
    read, change, save, checkImport };
}

function TaskImport({ open, onClose, importer }: {
  open: boolean;
  onClose: () => void;
  importer: ReturnType<typeof useTaskImport>;
}) {
  const { drafts, selected, reading, error, created, restored, pending, retry, checking, recoverable, locked,
    read, change, save, checkImport } = importer;
  return <section id="task-import" className="task-work-panel task-import" aria-labelledby="task-import-title" hidden={!open}>
    <header className="task-work-panel__heading"><h2 id="task-import-title">Импорт задач из .txt</h2>
      <Button type="button" variant="quiet" onClick={onClose}>Свернуть</Button>
    </header>
    <form className="task-form" aria-labelledby="task-import-title" aria-busy={reading || pending || checking} onSubmit={save}>
      <Field name="Файл .txt">
        <input type="file" accept=".txt,.md,text/plain,text/markdown" disabled={locked} onChange={event => void read(event)} />
      </Field>
      {reading ? <LoadingState label="Разбираем текст" /> : null}
      {drafts.length ? <>
        <p className="task-form__hint">Проверьте заголовки и описания. Отметьте до {TASK_NOTES_MAX_TASKS} задач за один раз.</p>
        <div className="task-import__drafts">
          {drafts.map(draft => <fieldset className="task-import__draft" key={draft.number}>
            <legend>Задача {draft.number}</legend>
            <label className="task-import__select"><input type="checkbox" checked={draft.selected}
              disabled={locked || (!draft.selected && selected.length >= TASK_NOTES_MAX_TASKS)}
              onChange={event => change(draft.number, { selected: event.target.checked })} />Включить в импорт</label>
            <Field name="Название">
              <input maxLength={titleLimit} value={draft.title} disabled={locked}
                onChange={event => change(draft.number, { title: event.target.value })} />
            </Field>
            <Field name="Описание">
              <textarea rows={3} maxLength={descriptionLimit} value={draft.description} disabled={locked}
                onChange={event => change(draft.number, { description: event.target.value })} />
            </Field>
          </fieldset>)}
        </div>
      </> : null}
      {created > 0 ? <Notice tone="success">
        {importSummary(created)}{drafts.length ? ` В черновике осталось ${drafts.length}.` : ""}
      </Notice> : null}
      {restored ? <p className="task-form__hint">Для следующей партии выберите файл заново и отметьте нужные строки.</p> : null}
      {error ? <Notice tone="error">{error}</Notice> : null}
      {retry ? <Notice tone="error">
        Результат импорта пока не подтверждён. Повторите тот же запрос, чтобы получить результат без повторного создания задач.
      </Notice> : null}
      {checking ? <LoadingState label="Проверяем результат импорта" /> : null}
      {recoverable ? <Notice tone="warning">
        Импорт пока не подтверждён. Проверьте снова или выберите тот же файл и отметьте прежние строки.
      </Notice> : null}
      {recoverable || retry ? <div className="task-actions">
        <Button type="button" variant="secondary" disabled={reading} onClick={() => void checkImport()}>Проверить ещё раз</Button>
      </div> : null}
      {drafts.length ? <div className="task-actions">
        <Button type="submit" disabled={(locked && !retry) || selected.length === 0}>
          {checking ? "Проверяем…" : pending ? "Создаём задачи…" : retry || recoverable ? "Повторить импорт" : "Создать выбранные задачи"}
        </Button>
        <span className="task-form__hint" aria-live="polite">Выбрано {selected.length} из {drafts.length}</span>
      </div> : null}
    </form>
  </section>;
}

function TaskBoard({ currentUser }: { currentUser: Assignee }) {
  const navigate = useNavigate();
  const { refresh } = useAuth();
  const { taskId } = useParams();
  const userId = currentUser.user_id;
  const creation = useSyncExternalStore(taskCreation.subscribe, () => taskCreation.get(userId));
  const [filters, setFilters] = useState(initialFilters);
  const [search, setSearch] = useState("");
  const [offsets, setOffsets] = useState([0]);
  const [createdTaskId, setCreatedTaskId] = useState<string | null>(null);
  const [importOpen, setImportOpen] = useState(() => Boolean(taskImports.get(userId)));
  const [accessDenied, setAccessDenied] = useState(false);
  const creating = taskId === "new";
  const checkCreation = useCallback(async () => {
    const failure = await taskCreation.recover(userId, async key => {
      const ids = await loadSubmittedTasks(key);
      return ids.length === 1 ? ids[0] : null;
    });
    if (isAccessError(failure?.error)) void refresh();
  }, [refresh, userId]);
  useEffect(() => {
    if (taskCreation.get(userId)?.state === "recoverable") void checkCreation();
  }, [checkCreation, userId]);
  useEffect(() => {
    if (creating && creation?.state === "confirmed" && taskCreation.consume(userId, creation)) {
      setCreatedTaskId(creation.result);
      navigate(boardPath + "/" + creation.result, { replace: true });
    }
  }, [creating, creation, navigate, userId]);
  const selected = taskId && taskIdPattern.test(taskId) ? taskId : null;
  const query = new URLSearchParams();
  for (const [name, value] of Object.entries(filters)) if (value) query.set(name, value);
  if (offsets.length > 1) query.set("offset", String(offsets.at(-1)));
  const list = useResource<TaskPage>(accessDenied || taskId ? null : apiPath + (query.size ? "?" + query.toString() : ""), undefined, refreshOptions);
  const detail = useResource<{ task: Task }>(accessDenied || !selected ? null : apiPath + "/" + encodeURIComponent(selected),
    undefined, refreshOptions);
  const hasFilters = Object.values(filters).some(Boolean);
  const today = todayInMoscow();

  function filter<K extends keyof TaskFilters>(name: K, value: TaskFilters[K]) {
    setFilters(previous => ({ ...previous, [name]: value }));
    setOffsets([0]);
  }

  function reset() {
    setFilters(initialFilters);
    setSearch("");
    setOffsets([0]);
  }

  function closeEditor() {
    navigate(boardPath, { replace: true });
  }

  function afterImport() {
    reset();
    if (!taskId && !query.size) void list.reload();
  }

  function denyAccess() {
    setAccessDenied(true);
    closeEditor();
    void refresh().finally(() => setAccessDenied(false));
  }

  const importer = useTaskImport(userId, importOpen && !taskId && !accessDenied, afterImport, denyAccess);

  if (accessDenied) return <LoadingState label="Проверяем доступ к задачам" />;
  if (creating) {
    if (creation?.state === "confirmed") return <LoadingState label="Открываем созданную задачу" />;
    return <section className="task-board task-workspace task-workspace--new">
      <TaskBack />
      <PageTitle title="Новая задача" />
      <section className="task-work-panel">
        <TaskForm reloadTask={detail.reload} currentUser={currentUser} creation={taskSubmissionRequest(creation)}
          recovery={creation?.state === "checking" || creation?.state === "recoverable" ? creation.state : undefined}
          onCheckCreation={() => void checkCreation()}
          onAccessError={denyAccess} onCancel={closeEditor} />
      </section>
    </section>;
  }
  if (taskId) {
    if (detail.data) return <TaskWorkspace key={taskId} task={detail.data.task} currentUser={currentUser}
      reload={detail.reload} onAccessError={denyAccess} notice={createdTaskId === taskId ? "Задача создана." : ""} />;
    return <section className="task-board">
      <TaskBack />
      {detail.error ? <ErrorState message={detail.error} onRetry={() => void detail.reload()} /> : selected ?
        <LoadingState label="Загружаем задачу" /> : <EmptyState title="Задача не найдена">Проверьте ссылку или откройте задачу из таблицы.</EmptyState>}
    </section>;
  }

  return <section className="task-board">
    <PageTitle title="Задачи команды" description="Общий список работы над сайтом и Discord-ботами."
      actions={<div className="task-actions">
        <Button type="button" variant="secondary" aria-expanded={importOpen} aria-controls="task-import"
          onClick={() => setImportOpen(open => !open)}>Импорт .txt</Button>
        <Link className="button button--primary" to={boardPath + "/new"}>
          {creation?.state === "confirmed" ? "Открыть созданную задачу" : creation ? "Продолжить создание" : "Новая задача"}
        </Link>
      </div>} />
    <TaskImport open={importOpen} importer={importer} onClose={() => setImportOpen(false)} />
    <section className="task-table-panel" aria-label="Список задач">
      <form className="task-filters" aria-label="Фильтры задач" onSubmit={(event) => {
        event.preventDefault();
        filter("q", search.trim());
      }}>
        <div className="task-search"><Field name="Поиск">
          <input type="search" maxLength={140} placeholder="Название или описание" value={search}
            onChange={(event) => setSearch(event.target.value)} />
        </Field><Button type="submit" variant="secondary" icon="search">Найти</Button></div>
        <Field name="Статус"><select value={filters.status} onChange={(event) => filter("status", event.target.value)}>
          <option value="">Все статусы</option>{statusOptions()}
        </select></Field>
        <Field name="Приоритет"><select value={filters.priority} onChange={(event) => filter("priority", event.target.value)}>
          <option value="">Любой приоритет</option>{priorityOptions()}
        </select></Field>
        <Field name="Исполнитель"><select value={filters.assignee} onChange={(event) => filter("assignee", event.target.value)}>
          <option value="">Все исполнители</option>
          <option value="mine">Мои задачи</option>
          <option value="unassigned">Без исполнителя</option>
        </select></Field>
        {hasFilters || search ? <Button type="button" variant="quiet" onClick={reset}>Сбросить</Button> : null}
      </form>
      {list.error ? <ErrorState message={list.error} onRetry={() => void list.reload()} /> : !list.data && list.loading ?
        <LoadingState label="Загружаем задачи" /> : !list.data?.tasks.length ?
          <EmptyState title={hasFilters ? "Задачи не найдены" : "Задач пока нет"}>{hasFilters ?
            "Измените поиск или сбросьте фильтры." : "Создайте первую задачу для команды."}</EmptyState> :
          <TableScroll label="Таблица задач">
            <table className="task-table" role="table">
              <thead role="rowgroup"><tr role="row"><th scope="col" role="columnheader">Задача</th><th scope="col" role="columnheader">Статус</th>
                <th scope="col" role="columnheader">Приоритет</th><th scope="col" role="columnheader">Исполнитель</th>
                <th scope="col" role="columnheader">Срок</th></tr></thead>
              <tbody role="rowgroup">{list.data.tasks.map(task => {
                const overdue = task.due_date && task.due_date < today && task.status !== "done";
                return <tr key={task.id} role="row">
                  <th scope="row" role="rowheader"><Link to={boardPath + "/" + task.id} className="task-table__title">{task.title}</Link></th>
                  <td role="cell"><span className="task-table__mobile-label" aria-hidden="true">Статус</span>
                    <span className={"task-status task-status--" + task.status}>{statuses[task.status]}</span></td>
                  <td role="cell"><span className="task-table__mobile-label" aria-hidden="true">Приоритет</span>
                    <span className={"task-priority task-priority--" + task.priority}>{priorities[task.priority]}</span></td>
                  <td role="cell" className={!task.assignee_name ? "task-muted" : undefined}>
                    <span className="task-table__mobile-label" aria-hidden="true">Исполнитель</span>
                    {task.assignee_name || (task.assignee_user_id ? "Участник команды" : "Без исполнителя")}
                  </td>
                  <td role="cell"><span className="task-table__mobile-label" aria-hidden="true">Срок</span>
                    {task.due_date ? <><time className={overdue ? "task-overdue" : undefined} dateTime={task.due_date}>
                    {formatDueDate(task.due_date)}
                  </time>{overdue ? <small className="task-overdue">Просрочено</small> : null}</> : "—"}</td>
                </tr>;
              })}</tbody>
            </table>
          </TableScroll>}
      {list.data && (offsets.length > 1 || list.data.next_offset !== null) ? <div className="task-pagination">
        <span>Страница {offsets.length}</span>
        <Button type="button" variant="secondary" disabled={offsets.length === 1}
          onClick={() => setOffsets(previous => previous.slice(0, -1))}>Назад</Button>
        <Button type="button" variant="secondary" disabled={list.data.next_offset === null}
          onClick={() => {
            const next = list.data?.next_offset;
            if (next != null) setOffsets(previous => [...previous, next]);
          }}>Далее</Button>
      </div> : null}
    </section>
  </section>;
}

export function StaffTasksPage() {
  const { me } = useAuth();
  if (!me?.permissions?.task_board) return <Notice tone="error">У вашей роли нет доступа к задачам команды.</Notice>;
  return <TaskBoard key={me.user.id} currentUser={{ user_id: me.user.id, display_name: me.user.display_name }} />;
}
