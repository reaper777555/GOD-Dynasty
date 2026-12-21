import { useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Icon } from "../components/icons";
import { Button, ErrorState, LoadingState, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { getErrorMessage } from "../lib";
import { useTaskMutationKey } from "./TaskScreenshots";

type ChecklistItem = { id: string; text: string; done: boolean };
type Work = { criteria: string; checklist: ChecklistItem[]; version: number; updated_at: string | null };

export function TaskWork({ taskUrl, onAccessError }: { taskUrl: string; onAccessError: () => void }) {
  const api = taskUrl + "/work";
  const resource = useResource<{ work: Work }>(api, undefined, { pollIntervalMs: 15_000, connectedPollIntervalMs: 90_000 });
  if (!resource.data) return <section className="task-work-panel" aria-label="Чек-лист и критерии приёмки">
    {resource.error ? <ErrorState message={resource.error} onRetry={() => void resource.reload()} />
      : <LoadingState label="Загружаем чек-лист" />}
  </section>;
  return <WorkSection api={api} current={resource.data.work} reload={resource.reload} onAccessError={onAccessError} />;
}

function WorkSection({ api, current, reload, onAccessError }: {
  api: string; current: Work; reload: () => Promise<void>; onAccessError: () => void;
}) {
  const [draft, setDraft] = useState<Work | null>(null);
  const [saved, setSaved] = useState<Work | null>(null);
  const latest = saved && saved.version > current.version ? saved : current;
  const visible = draft || latest;
  const newer = draft && draft.version !== latest.version;
  const done = visible.checklist.filter(item => item.done).length;
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const mutation = useTaskMutationKey();

  async function save(work: Work) {
    if (pending || work.version !== latest.version) return;
    const checklist = work.checklist.map(item => ({ ...item, text: item.text.trim() }));
    if (checklist.some(item => !item.text)) {
      setError("Заполните пустые пункты чек-листа.");
      return;
    }
    const body = JSON.stringify({ criteria: work.criteria.trim(), checklist, version: work.version });
    setPending(true);
    setError(null);
    try {
      const result = await apiRequest<{ work: Work }>(api, {
        method: "PUT", body, headers: { "Idempotency-Key": mutation.keyFor(body) },
      });
      setSaved(result.work);
      setDraft(null);
      mutation.reset();
      void reload();
    } catch (requestError) {
      if (requestError instanceof ApiError && (requestError.status === 401 || requestError.status === 403)) onAccessError();
      else {
        setError(getErrorMessage(requestError));
        if (requestError instanceof ApiError && requestError.status === 409) await reload();
      }
    } finally {
      setPending(false);
    }
  }

  function changeItem(id: string, changes: Partial<ChecklistItem>) {
    const updated = { ...visible, checklist: visible.checklist.map(item => item.id === id ? { ...item, ...changes } : item) };
    if (draft) setDraft(updated);
    else void save(updated);
  }

  function saveDraft(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (draft) void save(draft);
  }

  return <section className="task-work-panel" aria-labelledby="task-work-title">
    <header className="task-work-panel__heading">
      <div><h2 id="task-work-title">Чек-лист и приёмка</h2>
        {visible.checklist.length ? <span className="task-muted task-work-progress">Выполнено {done} из {visible.checklist.length}</span> : null}
      </div>
      {!draft ? <Button type="button" variant="quiet" onClick={() => { setError(null); setDraft(latest); }}>Изменить чек-лист</Button> : null}
    </header>
    <form className="task-checklist" onSubmit={saveDraft}>
      {draft ? <label className="task-field"><span>Критерии приёмки</span>
        <textarea rows={3} maxLength={4000} value={draft.criteria} disabled={pending}
          placeholder="По каким признакам команда поймёт, что задача решена?"
          onChange={event => setDraft({ ...draft, criteria: event.currentTarget.value })} />
      </label> : visible.criteria ? <p className="task-text">{visible.criteria}</p> : null}
      {visible.checklist.length ? <ul>
        {visible.checklist.map((item, index) => <li key={item.id}>
          <input type="checkbox" checked={item.done} disabled={pending}
            aria-label={draft ? "Выполнен пункт " + (index + 1) : item.text}
            onChange={event => changeItem(item.id, { done: event.currentTarget.checked })} />
          {draft ? <>
            <input type="text" aria-label={"Пункт " + (index + 1)} maxLength={200} disabled={pending}
              value={item.text} required onChange={event => changeItem(item.id, { text: event.currentTarget.value })} />
            <button type="button" className="icon-button" aria-label={"Удалить пункт " + (index + 1)} disabled={pending}
              onClick={() => setDraft({ ...draft, checklist: draft.checklist.filter(value => value.id !== item.id) })}>
              <Icon name="close" width="16" height="16" />
            </button>
          </> : <span>{item.text}</span>}
        </li>)}
      </ul> : !draft && !visible.criteria ? <p className="task-muted">Критерии и пункты пока не заданы.</p> : null}
      {error && !newer ? <Notice tone="error">{error}</Notice> : null}
      {newer && draft ? <Notice tone="warning">
        <div className="task-conflict">
          <strong>Коллега обновил чек-лист.</strong>
          <div className="task-actions">
            <Button type="button" variant="secondary" onClick={() => { setDraft(latest); setError(null); }}>Загрузить новую версию</Button>
            <Button type="button" variant="quiet" onClick={() => { setDraft({ ...draft, version: latest.version }); setError(null); }}>Использовать мой черновик</Button>
          </div>
        </div>
      </Notice> : null}
      {draft ? <div className="task-actions">
        <Button type="button" variant="quiet" disabled={pending || draft.checklist.length >= 30}
          onClick={() => setDraft({ ...draft, checklist: [...draft.checklist, { id: crypto.randomUUID(), text: "", done: false }] })}>
          Добавить пункт
        </Button>
        <Button type="submit" disabled={pending || Boolean(newer)}>{pending ? "Сохраняем…" : "Сохранить чек-лист"}</Button>
        <Button type="button" variant="secondary" disabled={pending} onClick={() => { setDraft(null); setError(null); }}>Отмена</Button>
      </div> : null}
    </form>
  </section>;
}
