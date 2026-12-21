import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiRequest } from "./api/client";
import { getErrorMessage } from "./lib";
import { liveRefreshIntervalMs, topicsForResource, useLiveUpdates } from "./liveUpdates";

export interface ResourceState<T> {
  data: T | null;
  loading: boolean;
  error: string | null;
  reload: () => Promise<void>;
}

const resourceTimeoutMs = 18_000;

export function useResource<T>(path: string | null, request?: RequestInit, {
  live = true, pollIntervalMs, connectedPollIntervalMs, clearOnNotFound = false,
}: {
  live?: boolean;
  pollIntervalMs?: number;
  connectedPollIntervalMs?: number;
  clearOnNotFound?: boolean;
} = {}): ResourceState<T> {
  const key = useMemo(() => ({ path, request }), [path, request]);
  const [state, setState] = useState<{ key: typeof key; data: T | null; loading: boolean; error: string | null }>(() => ({
    key, data: null, loading: Boolean(path), error: null,
  }));
  const scope = useRef<{ key: typeof key; reload: () => Promise<void>; schedule: () => void } | null>(null);
  const liveAllowed = useRef(live);
  const liveUpdates = useLiveUpdates();

  useEffect(() => {
    liveAllowed.current = live;
    scope.current?.schedule();
  }, [live]);

  useEffect(() => {
    const { path, request } = key;
    if (!path) return;
    const topics = topicsForResource(path);
    let pending: AbortController | null = null;
    let liveTimer: number | undefined;
    let pollTimer: number | undefined;
    let lastStarted = -Infinity;
    let lastSettled = -Infinity;
    let invalidated = false;
    let extraDelayMs = 0;
    let denied = false;

    function canRefresh() {
      return scope.current === current && invalidated && liveAllowed.current && !pending && !denied
        && document.visibilityState === "visible";
    }

    function schedule() {
      if (!canRefresh() || liveTimer !== undefined) return;
      liveTimer = window.setTimeout(() => {
        liveTimer = undefined;
        if (canRefresh()) void load(true);
      }, Math.max(100, lastStarted + liveRefreshIntervalMs - performance.now()) + extraDelayMs);
    }

    function invalidate(delayMs = 0) {
      if (!invalidated) extraDelayMs = delayMs;
      else if (delayMs < extraDelayMs) {
        extraDelayMs = delayMs;
        window.clearTimeout(liveTimer);
        liveTimer = undefined;
      }
      invalidated = true;
      schedule();
    }

    function schedulePoll() {
      window.clearTimeout(pollTimer);
      if (!pollIntervalMs || pending || denied || document.visibilityState !== "visible") return;
      const interval = connectedPollIntervalMs && topics && liveUpdates?.hasConfirmedTopics(topics)
        ? connectedPollIntervalMs : pollIntervalMs;
      pollTimer = window.setTimeout(invalidate, Math.max(0, lastSettled + interval - performance.now()));
    }

    async function load(quiet = false) {
      if (scope.current !== current || !path) return;
      pending?.abort();
      window.clearTimeout(pollTimer);
      window.clearTimeout(liveTimer);
      liveTimer = undefined;
      const controller = new AbortController();
      pending = controller;
      lastStarted = performance.now();
      invalidated = false;
      extraDelayMs = 0;
      denied = false;
      const isLatest = () => scope.current === current && pending === controller;
      if (!quiet) setState(previous => ({ key, data: previous.key === key ? previous.data : null, loading: true, error: null }));

      const external = request?.signal;
      const forwardAbort = () => controller.abort(external?.reason);
      let stop!: () => void;
      let timedOut = false;
      const interrupted = new Promise<never>((_, reject) => {
        stop = () => reject(controller.signal.reason);
        controller.signal.addEventListener("abort", stop, { once: true });
      });
      if (external?.aborted) forwardAbort();
      else external?.addEventListener("abort", forwardAbort, { once: true });
      const timeout = window.setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, resourceTimeoutMs);
      try {
        const response = controller.signal.aborted ? interrupted
          : Promise.race([interrupted, apiRequest<T>(path, { ...request, signal: controller.signal })]);
        const data = await response;
        if (!isLatest()) return;
        if (quiet && !liveAllowed.current) invalidated = true;
        else setState({ key, data, loading: false, error: null });
      } catch (requestError) {
        if (!isLatest()) return;
        denied = requestError instanceof ApiError && (requestError.status === 401 || requestError.status === 403);
        const clearData = denied || (clearOnNotFound && requestError instanceof ApiError && requestError.status === 404);
        const error = timedOut ? "Сервер отвечает слишком долго. Попробуйте ещё раз."
          : controller.signal.aborted ? null : getErrorMessage(requestError);
        setState(previous => quiet && !clearData ? previous : { key, data: clearData ? null : previous.data, loading: false, error });
      } finally {
        window.clearTimeout(timeout);
        controller.signal.removeEventListener("abort", stop);
        external?.removeEventListener("abort", forwardAbort);
        if (isLatest()) {
          lastSettled = performance.now();
          pending = null;
          schedule();
          schedulePoll();
        }
      }
    }

    const current = { key, reload: () => load(), schedule };
    scope.current = current;
    const confirmationChanged = connectedPollIntervalMs && topics ? () => {
      schedulePoll();
      // Catch any revision published between the initial read and topic subscription.
      if (liveUpdates?.hasConfirmedTopics(topics)) invalidate();
    } : undefined;
    const unsubscribe = topics && liveUpdates?.subscribe(topics, invalidate, !pollIntervalMs, confirmationChanged);
    void load();
    if (pollIntervalMs) document.addEventListener("visibilitychange", schedulePoll);
    return () => {
      scope.current = null;
      unsubscribe?.();
      window.clearTimeout(liveTimer);
      if (pollIntervalMs) document.removeEventListener("visibilitychange", schedulePoll);
      window.clearTimeout(pollTimer);
      pending?.abort();
    };
  }, [key, liveUpdates, pollIntervalMs, connectedPollIntervalMs, clearOnNotFound]);

  const reload = useCallback(async () => {
    if (scope.current?.key === key) await scope.current.reload();
  }, [key]);

  const visible = state.key === key ? state : { data: null, loading: Boolean(path), error: null };
  return { data: visible.data, loading: visible.loading, error: visible.error, reload };
}

export function useMutationState() {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);

  const run = useCallback(async <T,>(action: () => Promise<T>, success: string) => {
    setPending(true);
    setError(null);
    setMessage(null);
    try {
      const result = await action();
      setMessage(success);
      return result;
    } catch (requestError) {
      setError(getErrorMessage(requestError));
      return null;
    } finally {
      setPending(false);
    }
  }, []);

  return { pending, error, message, run, clearMessage: () => setMessage(null) };
}
