import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { useResource } from "./hooks";

function delayedResponse() {
  let complete!: (value: Response) => void;
  const pending = new Promise<Response>(resolve => { complete = resolve; });
  return { pending, complete };
}

afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it("cancels reads on navigation and ignores late data for the former route", async () => {
  const first = delayedResponse();
  const next = delayedResponse();
  const fetch = vi.fn((_path: string, _init: RequestInit) => first.pending).mockReturnValueOnce(first.pending)
    .mockReturnValueOnce(next.pending);
  vi.stubGlobal("fetch", fetch);
  const { result, rerender, unmount } = renderHook((path: string) => useResource<{ value: string }>(path), {
    initialProps: "/api/first",
  });
  rerender("/api/next");
  expect(fetch.mock.calls[0]?.[1].signal?.aborted).toBe(true);
  expect(fetch.mock.calls[1]?.[1].signal?.aborted).toBe(false);
  expect(result.current.loading).toBe(true);
  await act(async () => next.complete(Response.json({ value: "next" })));
  await act(async () => first.complete(Response.json({ value: "first" })));
  expect(result.current.data).toEqual({ value: "next" });

  rerender("/api/leaving");
  unmount();
  expect(fetch.mock.calls[2]?.[1].signal?.aborted).toBe(true);
});

it.each([401, 403])("retains accurate data while refreshing but clears it immediately on %i", async status => {
  const first = delayedResponse();
  const next = delayedResponse();
  vi.stubGlobal("fetch", vi.fn().mockReturnValueOnce(first.pending).mockReturnValueOnce(next.pending));
  const { result } = renderHook(() => useResource<{ value: string }>("/api/private"));
  await act(async () => first.complete(Response.json({ value: "previously allowed" })));
  let refresh!: Promise<void>;
  act(() => { refresh = result.current.reload(); });
  expect(result.current).toMatchObject({ data: { value: "previously allowed" }, loading: true });
  await act(async () => {
    next.complete(Response.json({ error: "Доступ закрыт" }, { status }));
    await refresh;
  });
  expect(result.current).toMatchObject({ data: null, loading: false, error: "Доступ закрыт" });
});

it("ends an unresponsive read and lets the same view retry without the aborted request", async () => {
  vi.useFakeTimers();
  const stalled = delayedResponse();
  const fetch = vi.fn((_path: string, _init: RequestInit) => stalled.pending)
    .mockReturnValueOnce(stalled.pending)
    .mockResolvedValueOnce(Response.json({ value: "fresh" }));
  vi.stubGlobal("fetch", fetch);
  const request = { method: "POST", body: JSON.stringify({ q: "fixture" }) };
  const { result } = renderHook(() => useResource<{ value: string }>("/api/private/search", request));
  await act(() => vi.advanceTimersByTimeAsync(18_000));
  expect(fetch.mock.calls[0]?.[1].signal?.aborted).toBe(true);
  expect(result.current).toMatchObject({ data: null, loading: false, error: "Сервер отвечает слишком долго. Попробуйте ещё раз." });

  await act(() => result.current.reload());
  expect(fetch.mock.calls[1]?.[1]).toMatchObject(request);
  expect(fetch.mock.calls[1]?.[1].signal?.aborted).toBe(false);
  await act(async () => stalled.complete(Response.json({ value: "outdated" })));
  expect(result.current).toMatchObject({ data: { value: "fresh" }, loading: false, error: null });
});
