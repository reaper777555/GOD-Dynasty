import { useCallback, useEffect, useRef, useState, useSyncExternalStore, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { ImagePreview } from "../components/ImagePreview";
import { Avatar, Button, ErrorState, LoadingState, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate, getErrorMessage } from "../lib";
import { TaskScreenshots, useTaskScreenshots } from "./TaskScreenshots";
import { createTaskSubmissionStore, isUncertainTaskRequest, taskSubmissionRequest } from "./taskSubmissions";

interface Comment {
  id: number;
  author_name: string;
  body: string;
  created_at: string;
  attachments: { id: number; media_type: string }[];
}

const commentSubmissions = createTaskSubmissionStore<string, number>({ namespace: "comment" });

export function TaskDiscussion({ taskUrl, userId, onAccessError }: { taskUrl: string; userId: string; onAccessError: () => void }) {
  const { refresh } = useAuth();
  const api = taskUrl + "/comments";
  const scope = JSON.stringify([userId, taskUrl]);
  const attempt = useSyncExternalStore(commentSubmissions.subscribe, () => commentSubmissions.get(scope));
  const request = taskSubmissionRequest(attempt);
  const [pages, setPages] = useState<number[]>([]);
  const before = pages.at(-1);
  const comments = useResource<{ comments: Comment[]; next_before: number | null }>(
    api + (before === undefined ? "" : "?before=" + before), undefined,
    { pollIntervalMs: 15_000, connectedPollIntervalMs: 90_000 },
  );
  const [body, setBody] = useState(request?.payload ?? "");
  const [error, setError] = useState<string | null>(null);
  const [confirmed, setConfirmed] = useState(false);
  const screenshots = useTaskScreenshots(request?.files);
  const { clear } = screenshots;
  const { reload } = comments;
  const mounted = useRef(false);
  const checkComment = useCallback(async () => {
    const failure = await commentSubmissions.recover(scope, async key => {
      const receipt = await apiRequest<{ comment_id: number | null }>(api + "/submission", {
        headers: { "Idempotency-Key": key },
        signal: AbortSignal.timeout(8_000),
      });
      const commentId = receipt?.comment_id;
      if (commentId === null) return null;
      if (typeof commentId !== "number" || !Number.isSafeInteger(commentId) || commentId <= 0) {
        throw new Error("Не удалось проверить отправку комментария.");
      }
      return commentId;
    });
    if (failure?.error instanceof ApiError && (failure.error.status === 401 || failure.error.status === 403)) void refresh();
  }, [api, refresh, scope]);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  useEffect(() => {
    if (commentSubmissions.get(scope)?.state === "recoverable") void checkComment();
  }, [checkComment, scope]);
  useEffect(() => {
    if (attempt?.state !== "confirmed" || !commentSubmissions.consume(scope, attempt)) return;
    setBody("");
    clear();
    setConfirmed(true);
    if (before !== undefined) setPages([]);
    else void reload();
  }, [attempt, before, clear, reload, scope]);
  const checking = attempt?.state === "checking";
  const recoverable = attempt?.state === "recoverable";
  const locked = Boolean(attempt && !recoverable);
  const pending = request?.state === "sending";

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const text = body.trim();
    if (pending || checking || (!text && !screenshots.files.length)) return;
    setError(null);
    setConfirmed(false);
    const failure = await commentSubmissions.send(scope, text, screenshots.files, async submission => {
      const data = new FormData();
      data.set("body", submission.payload);
      for (const file of submission.files) data.append("screenshots", file);
      const response = await apiRequest<{ comment: Comment }>(api, {
        method: "POST", body: data, headers: { "Idempotency-Key": submission.key },
      });
      const commentId = response?.comment?.id;
      if (!Number.isSafeInteger(commentId) || commentId <= 0) throw new Error("Не удалось подтвердить отправку.");
      return commentId;
    });
    if (failure && mounted.current) {
      const requestError = failure.error;
      if (requestError instanceof ApiError && (requestError.status === 401 || requestError.status === 403)) onAccessError();
      else if (!failure.uncertain || (recoverable && !isUncertainTaskRequest(requestError))) {
        setError(getErrorMessage(requestError));
      }
    }
  }

  return <section className="task-work-panel task-discussion" aria-labelledby="task-discussion-title">
    <header className="task-work-panel__heading"><h2 id="task-discussion-title">Обсуждение</h2></header>
    <form className="task-discussion__composer" aria-busy={pending || checking} onSubmit={submit}
      onPaste={event => { if (!locked) screenshots.onPaste(event); }}>
      <label className="task-field">
        <span>Комментарий</span>
        <textarea rows={3} maxLength={6000} placeholder="Напишите, что сделали или что нужно уточнить"
          value={body} onChange={event => setBody(event.currentTarget.value)} disabled={locked} />
      </label>
      <TaskScreenshots input={screenshots} disabled={locked} />
      {error ? <Notice tone="error">{error}</Notice> : null}
      {confirmed ? <Notice tone="success">Комментарий отправлен.</Notice> : null}
      {request?.state === "unconfirmed" ? <Notice tone="warning">
        Отправка пока не подтверждена. Повторите отправку с тем же комментарием и скриншотами.
      </Notice> : null}
      {checking ? <LoadingState label="Проверяем отправку комментария" /> : null}
      {recoverable ? <Notice tone="warning">
        Отправка пока не подтверждена. Проверьте снова или введите тот же комментарий и заново приложите скриншоты.
      </Notice> : null}
      <div className="task-actions">
        <Button type="submit" disabled={pending || checking || attempt?.state === "confirmed" || (!body.trim() && !screenshots.files.length)}>
          {checking ? "Проверяем…" : pending ? "Отправляем…" : request || recoverable ? "Повторить отправку" : "Отправить"}
        </Button>
        {recoverable || request?.state === "unconfirmed" ? <Button type="button" variant="secondary"
          onClick={() => void checkComment()}>Проверить ещё раз</Button> : null}
      </div>
    </form>
    {comments.error && !comments.data ? <ErrorState message={comments.error} onRetry={() => void comments.reload()} />
      : !comments.data ? <LoadingState label="Загружаем обсуждение" />
        : !comments.data.comments.length ? <p className="task-discussion__empty task-muted">Комментариев пока нет.</p>
          : <ol className="task-comments">
            {comments.data.comments.map(comment => <li key={comment.id}>
              <div className="task-comment__header">
                <Avatar name={comment.author_name} size="sm" />
                <strong>{comment.author_name || "Участник команды"}</strong>
                <time dateTime={comment.created_at}>{formatDate(comment.created_at, true)}</time>
              </div>
              {comment.body ? <p className="task-text">{comment.body}</p> : null}
              {comment.attachments.length ? <ul className="task-comment__images">
                {comment.attachments.filter(attachment => Number.isSafeInteger(attachment.id) && attachment.id > 0)
                  .map((attachment, index) => {
                    const src = taskUrl + "/attachments/" + attachment.id;
                    return <li key={attachment.id}>
                      <ImagePreview src={src} alt={"Скриншот " + (index + 1) + " к комментарию"} fallback="Скриншот недоступен" />
                      <a href={src + "?download=1"} download aria-label={"Скачать скриншот " + (index + 1)}>Скачать</a>
                    </li>;
                  })}
              </ul> : null}
            </li>)}
          </ol>}
    {comments.data && (pages.length > 0 || comments.data.next_before != null) ? <div className="task-discussion__pages task-actions">
      <Button type="button" variant="quiet" disabled={!pages.length}
        onClick={() => setPages(previous => previous.slice(0, -1))}>Новее</Button>
      <Button type="button" variant="quiet" disabled={comments.data.next_before == null}
        onClick={() => {
          const next = comments.data?.next_before;
          if (next != null) setPages(previous => [...previous, next]);
        }}>Раньше</Button>
    </div> : null}
  </section>;
}
