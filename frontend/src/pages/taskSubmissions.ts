import { ApiError } from "../api/client";

export type TaskSubmissionRequest<Payload> = {
  state: "sending" | "unconfirmed";
  key: string;
  payload: Payload;
  files: readonly File[];
};

type TaskReceiptAttempt = {
  state: "checking" | "recoverable";
  key: string;
  payload?: never;
  files?: never;
};

type TaskSubmission<Payload, Result> =
  | TaskSubmissionRequest<Payload>
  | TaskReceiptAttempt
  | { state: "confirmed"; result: Result };

type TaskSubmissionOptions = {
  namespace: "create" | "import" | "comment" | "adjustment" | "reset" | "giveaway" | "purchase" | "support";
  isUncertain?: (error: unknown) => boolean;
};

const receiptUuid = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i;

const unconfirmedSubmissions = new Set<object>();

function warnAboutUnconfirmedSubmission(event: BeforeUnloadEvent) {
  event.preventDefault();
  event.returnValue = true;
}

export function isUncertainTaskRequest(error: unknown) {
  return !(error instanceof ApiError) || error.status >= 500 || [408, 409, 425, 429].includes(error.status);
}

export function taskSubmissionStorageKey(namespace: TaskSubmissionOptions["namespace"], scope: string) {
  if (namespace === "adjustment" || namespace === "reset" || namespace === "giveaway" || namespace === "purchase") return `god.economy-receipt:${namespace}:${scope}`;
  return `god.task-receipt:${namespace}:${scope}`;
}

export function taskSubmissionRequest<Payload, Result>(attempt: TaskSubmission<Payload, Result> | null | undefined) {
  return attempt?.state === "sending" || attempt?.state === "unconfirmed" ? attempt : null;
}

export function createTaskSubmissionStore<Payload, Result>(
  options: TaskSubmissionOptions | ((error: unknown) => boolean) = isUncertainTaskRequest,
) {
  const namespace = typeof options === "function" ? null : options.namespace;
  const isUncertain = typeof options === "function" ? options : options.isUncertain ?? isUncertainTaskRequest;
  const attempts = new Map<string, TaskSubmission<Payload, Result>>();
  const listeners = new Set<() => void>();

  function readReceiptKey(scope: string) {
    if (!namespace) return null;
    try {
      const key = window.sessionStorage.getItem(taskSubmissionStorageKey(namespace, scope));
      return key && receiptUuid.test(key) ? key : null;
    } catch {
      return null;
    }
  }

  function rememberReceiptKey(scope: string, key: string | null) {
    if (!namespace) return;
    try {
      const storageKey = taskSubmissionStorageKey(namespace, scope);
      if (key) window.sessionStorage.setItem(storageKey, key);
      else window.sessionStorage.removeItem(storageKey);
    } catch {
      // Browsers can disable session storage. The in-memory recovery still works.
    }
  }

  function get(scope: string) {
    const existing = attempts.get(scope);
    if (existing) return existing;
    const key = readReceiptKey(scope);
    if (!key) return null;
    const recovered: TaskReceiptAttempt = { state: "recoverable", key };
    attempts.set(scope, recovered);
    return recovered;
  }

  function store(scope: string, attempt: TaskSubmission<Payload, Result> | null) {
    const previous = attempts.get(scope);
    if (previous) unconfirmedSubmissions.delete(previous);
    if (attempt) {
      attempts.set(scope, attempt);
      if (taskSubmissionRequest(attempt) || attempt.state === "checking") unconfirmedSubmissions.add(attempt);
    } else {
      attempts.delete(scope);
    }
    if (unconfirmedSubmissions.size) window.addEventListener("beforeunload", warnAboutUnconfirmedSubmission);
    else window.removeEventListener("beforeunload", warnAboutUnconfirmedSubmission);
    for (const listener of listeners) listener();
  }

  return {
    get,
    subscribe(listener: () => void) {
      listeners.add(listener);
      return () => { listeners.delete(listener); };
    },
    consume(scope: string, attempt: TaskSubmission<Payload, Result>) {
      if (attempt.state !== "confirmed" || attempts.get(scope) !== attempt) return false;
      rememberReceiptKey(scope, null);
      store(scope, null);
      return true;
    },
    discardUnconfirmed(scope: string, key: string) {
      const attempt = get(scope);
      if ((attempt?.state !== "unconfirmed" && attempt?.state !== "recoverable") || attempt.key !== key) return false;
      rememberReceiptKey(scope, null);
      store(scope, null);
      return true;
    },
    async recover(scope: string, lookup: (key: string) => Promise<Result | null>) {
      const previous = get(scope);
      if (previous?.state !== "recoverable" && previous?.state !== "unconfirmed") return;
      store(scope, { state: "checking", key: previous.key });
      try {
        const result = await lookup(previous.key);
        store(scope, result === null ? previous : { state: "confirmed", result });
      } catch (error) {
        store(scope, previous);
        return { error };
      }
    },
    async send(scope: string, payload: Payload, files: readonly File[],
      transmit: (request: TaskSubmissionRequest<Payload>) => Promise<Result>) {
      const previous = get(scope);
      if (previous && previous.state !== "unconfirmed" && previous.state !== "recoverable") return;
      const request: TaskSubmissionRequest<Payload> = previous?.state === "unconfirmed" ? { ...previous, state: "sending" } : {
        state: "sending", key: previous?.key ?? crypto.randomUUID(), payload, files: [...files],
      };
      rememberReceiptKey(scope, request.key);
      store(scope, request);
      try {
        const result = await transmit(request);
        store(scope, { state: "confirmed", result });
      } catch (error) {
        const uncertainByError = isUncertain(error);
        const uncertain = Boolean(previous) || uncertainByError;
        if (!uncertain) {
          rememberReceiptKey(scope, null);
          store(scope, null);
        } else if (previous?.state === "recoverable" && !uncertainByError) {
          store(scope, { state: "recoverable", key: request.key });
        } else {
          store(scope, { ...request, state: "unconfirmed" });
        }
        return { error, uncertain };
      }
    },
  };
}
