import { act, cleanup, renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { useResource } from "./hooks";
import { LiveUpdatesProvider } from "./liveUpdates";

class FixtureSource extends EventTarget {
  static instances: FixtureSource[] = [];
  closed = false;

  constructor(readonly url: string) {
    super();
    FixtureSource.instances.push(this);
  }

  close() { this.closed = true; }
  ready(topics: string[] = []) {
    this.dispatchEvent(new MessageEvent("ready", { data: JSON.stringify({ topics }) }));
  }
  refresh(topics: string[]) {
    this.dispatchEvent(new MessageEvent("refresh", { data: JSON.stringify({ topics }) }));
  }
}

const wrapper = ({ children }: { children: ReactNode }) => <LiveUpdatesProvider sessionKey="session-1">{children}</LiveUpdatesProvider>;
const advance = (ms = 0) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

function setupStream() {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FixtureSource);
  vi.spyOn(Math, "random").mockReturnValue(0);
  let visibility: DocumentVisibilityState = "visible";
  vi.spyOn(document, "visibilityState", "get").mockImplementation(() => visibility);
  return (next: DocumentVisibilityState) => {
    visibility = next;
    document.dispatchEvent(new Event("visibilitychange"));
  };
}

afterEach(() => {
  cleanup();
  FixtureSource.instances = [];
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("uses one visible stream, coalesces matching refreshes quietly and catches up after hiding", async () => {
  const setVisibility = setupStream();
  let finishRefresh!: (response: Response) => void;
  const pending = new Promise<Response>(resolve => { finishRefresh = resolve; });
  const fetch = vi.fn()
    .mockResolvedValueOnce(Response.json({ value: 1 }))
    .mockResolvedValueOnce(Response.json({ value: 2 }))
    .mockReturnValueOnce(pending)
    .mockImplementation(async () => Response.json({ value: 4 }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(() => ({
    activity: useResource<{ value: number }>("/api/me/activity?period=7d"),
    roster: useResource<{ value: number }>("/api/me/roster"),
  }), { wrapper });
  await advance();
  const source = FixtureSource.instances[0]!;
  expect(source.url).toBe("/api/live/events");
  expect(FixtureSource.instances).toHaveLength(1);
  source.dispatchEvent(new Event("open"));
  source.dispatchEvent(new Event("ready"));
  source.refresh(["unknown", "activity"]);
  source.refresh(["activity"]);
  await advance(4_999);
  expect(fetch).toHaveBeenCalledTimes(2);
  await advance(1);
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(fetch.mock.calls[2]?.[0]).toBe("/api/me/activity?period=7d");
  expect(result.current.activity).toMatchObject({ loading: false, data: { value: 1 } });
  await act(async () => finishRefresh(Response.json({ value: 3 })));
  expect(result.current.activity.data).toEqual({ value: 3 });
  expect(result.current.roster.data).toEqual({ value: 2 });

  setVisibility("hidden");
  expect(source.closed).toBe(true);
  source.refresh(["activity", "roster"]);
  await advance(120_000);
  expect(fetch).toHaveBeenCalledTimes(3);
  setVisibility("visible");
  expect(FixtureSource.instances).toHaveLength(2);
  FixtureSource.instances[1]?.dispatchEvent(new Event("ready"));
  await advance(100);
  expect(fetch).toHaveBeenCalledTimes(5);
  expect(result.current.activity.data).toEqual({ value: 4 });
  expect(result.current.roster.data).toEqual({ value: 4 });
});

it("refreshes the open replay after a new roster arrives without refreshing the inbox", async () => {
  setupStream();
  const detail = "/api/admin/capture-replays/fixture-replay";
  const inbox = "/api/admin/capture-replays";
  const fetch = vi.fn(async (_url: string) => Response.json({ ok: true }));
  vi.stubGlobal("fetch", fetch);
  renderHook(() => {
    useResource(detail);
    useResource(inbox);
  }, { wrapper });
  await advance();
  const source = FixtureSource.instances[0]!;
  source.ready(["capture_replays", "majestic_presence"]);
  source.refresh(["majestic_presence"]);
  await advance(5_100);
  expect(fetch.mock.calls.map(([url]) => url)).toEqual([detail, inbox, detail]);
});

it("adds the tab's broadcast delay after the refresh debounce and leaves reconnect catch-up on its usual timer", async () => {
  const setVisibility = setupStream();
  vi.mocked(Math.random).mockReturnValue(0.65);
  let count = 0;
  const fetch = vi.fn(async () => Response.json({ value: ++count }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(() => useResource<{ value: number }>("/api/me/majestic-auctions"), { wrapper });
  await advance();
  expect(fetch).toHaveBeenCalledTimes(1);

  const source = FixtureSource.instances[0]!;
  source.dispatchEvent(new Event("ready"));
  source.refresh(["majestic_auctions"]);
  await advance(1_000);
  source.refresh(["majestic_auctions"]);
  await advance(4_649);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(result.current).toMatchObject({ loading: false, data: { value: 1 } });
  await advance(1);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(result.current.data).toEqual({ value: 2 });

  await advance(5_000);
  source.refresh(["majestic_auctions"]);
  setVisibility("hidden");
  await advance(20);
  setVisibility("visible");
  FixtureSource.instances[1]?.dispatchEvent(new Event("ready"));
  await advance(100);
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(result.current.data).toEqual({ value: 3 });
});

it("uses visible fallback during a stream outage and drops private rows on denied refresh", async () => {
  const setVisibility = setupStream();
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ value: "private" }))
    .mockResolvedValueOnce(Response.json({ error: "Доступ закрыт" }, { status: 403 }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(() => useResource<{ value: string }>("/api/staff/audit?limit=150"), { wrapper });
  await advance();
  FixtureSource.instances[0]?.dispatchEvent(new Event("open"));
  FixtureSource.instances[0]?.dispatchEvent(new Event("error"));
  await advance(2_999);
  expect(FixtureSource.instances).toHaveLength(1);
  await advance(1);
  expect(FixtureSource.instances).toHaveLength(2);
  await advance(56_999);
  expect(fetch).toHaveBeenCalledTimes(1);
  await advance(101);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(result.current).toMatchObject({ data: null, loading: false, error: "Доступ закрыт" });
  FixtureSource.instances.at(-1)?.dispatchEvent(new Event("open"));
  FixtureSource.instances.at(-1)?.refresh(["audit"]);
  await advance(120_000);
  expect(fetch).toHaveBeenCalledTimes(2);
  setVisibility("hidden");
});

it("spreads reconnects and retries immediately when the browser comes online", async () => {
  setupStream();
  vi.mocked(Math.random).mockReturnValue(0.5);
  renderHook(() => null, { wrapper });
  FixtureSource.instances[0]?.dispatchEvent(new Event("ready"));
  FixtureSource.instances[0]?.dispatchEvent(new Event("error"));
  await advance(5_999);
  expect(FixtureSource.instances).toHaveLength(1);
  await advance(1);
  expect(FixtureSource.instances).toHaveLength(2);
  FixtureSource.instances[1]?.dispatchEvent(new Event("error"));
  window.dispatchEvent(new Event("online"));
  expect(FixtureSource.instances).toHaveLength(3);
  await advance(40_000);
  expect(FixtureSource.instances).toHaveLength(3);
});

it("refreshes both the auction list and open detail on its own event", async () => {
  setupStream();
  const endpoint = "/api/me/majestic-auctions";
  const lotUrl = `${endpoint}/123456789abc000000000061`;
  const fetch = vi.fn(async (_url: string) => Response.json({}));
  vi.stubGlobal("fetch", fetch);
  renderHook(() => {
    useResource(endpoint, undefined, { pollIntervalMs: 15_000 });
    useResource(lotUrl, undefined, { pollIntervalMs: 15_000 });
    useResource("/api/me/roster");
  }, { wrapper });
  await advance();
  const source = FixtureSource.instances[0]!;
  source.dispatchEvent(new Event("open"));
  source.refresh(["majestic_auctions"]);
  await advance(5_100);
  expect(fetch.mock.calls.slice(3).map(([url]) => url)).toEqual([endpoint, lotUrl]);
});

const auctionPath = "/api/me/majestic-auctions";
const auctionPolling = { pollIntervalMs: 15_000, connectedPollIntervalMs: 60_000 };

it("uses auction events and the slower safety poll only after confirming the topic", async () => {
  setupStream();
  const lotPath = `${auctionPath}/123456789abc000000000061`;
  const rosterPath = "/api/me/roster";
  const fetch = vi.fn(async (_url: string) => Response.json({}));
  const reads = (path: string) => fetch.mock.calls.filter(([url]) => url === path).length;
  vi.stubGlobal("fetch", fetch);
  renderHook(() => {
    useResource(auctionPath, undefined, auctionPolling);
    useResource(lotPath, undefined, auctionPolling);
    useResource(rosterPath, undefined, { pollIntervalMs: 15_000 });
  }, { wrapper });
  await advance();
  const source = FixtureSource.instances[0]!;
  source.dispatchEvent(new Event("open"));
  source.ready(["majestic_auctions"]);
  await advance(5_000);
  expect([reads(auctionPath), reads(lotPath)]).toEqual([2, 2]);
  await advance(15_200);
  expect([reads(auctionPath), reads(lotPath), reads(rosterPath)]).toEqual([2, 2, 2]);
  source.refresh(["majestic_auctions"]);
  await advance(100);
  expect([reads(auctionPath), reads(lotPath)]).toEqual([3, 3]);
  await advance(59_999);
  expect([reads(auctionPath), reads(lotPath)]).toEqual([3, 3]);
  await advance(101);
  expect([reads(auctionPath), reads(lotPath)]).toEqual([4, 4]);
});

it("keeps the auction fallback on transport open and ready without the auction topic", async () => {
  setupStream();
  const fetch = vi.fn(async () => Response.json({}));
  vi.stubGlobal("fetch", fetch);
  renderHook(() => useResource(auctionPath, undefined, auctionPolling), { wrapper });
  await advance();
  const source = FixtureSource.instances[0]!;
  source.dispatchEvent(new Event("open"));
  await advance(15_100);
  expect(fetch).toHaveBeenCalledTimes(2);
  source.ready(["news_public", "unknown"]);
  await advance(15_100);
  expect(fetch).toHaveBeenCalledTimes(3);
});

it("restores the fast auction poll on disconnect and ignores confirmations from an old session", async () => {
  setupStream();
  const fetch = vi.fn(async () => Response.json({}));
  vi.stubGlobal("fetch", fetch);
  let session = "session-1";
  const { rerender } = renderHook(() => useResource(auctionPath, undefined, auctionPolling), {
    wrapper: ({ children }) => <LiveUpdatesProvider sessionKey={session}>{children}</LiveUpdatesProvider>,
  });
  await advance();
  const first = FixtureSource.instances[0]!;
  first.ready(["majestic_auctions"]);
  await advance(5_000);
  expect(fetch).toHaveBeenCalledTimes(2);
  first.dispatchEvent(new Event("error"));
  await advance(3_000);
  const second = FixtureSource.instances[1]!;
  expect(first.closed).toBe(true);
  first.ready(["majestic_auctions"]);
  second.ready();
  await advance(2_000);
  expect(fetch).toHaveBeenCalledTimes(3);
  await advance(15_100);
  expect(fetch).toHaveBeenCalledTimes(4);

  second.ready(["majestic_auctions"]);
  await advance(5_000);
  expect(fetch).toHaveBeenCalledTimes(5);
  session = "session-2";
  rerender();
  expect(second.closed).toBe(true);
  second.ready(["majestic_auctions"]);
  FixtureSource.instances[2]?.ready();
  await advance(15_100);
  expect(fetch).toHaveBeenCalledTimes(6);
});

it("waits for a slow read before scheduling the next poll and coalesces the catch-up on return", async () => {
  const setVisibility = setupStream();
  let finishInitial!: (response: Response) => void;
  const initial = new Promise<Response>(resolve => { finishInitial = resolve; });
  const fetch = vi.fn().mockReturnValueOnce(initial)
    .mockResolvedValueOnce(Response.json({ value: 2 }))
    .mockResolvedValueOnce(Response.json({ value: 3 }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(() => useResource<{ value: number }>("/api/me/majestic-auctions", undefined, { pollIntervalMs: 15_000 }), { wrapper });
  FixtureSource.instances[0]?.dispatchEvent(new Event("ready"));

  await advance(16_000);
  expect(fetch).toHaveBeenCalledTimes(1);
  await act(async () => finishInitial(Response.json({ value: 1 })));
  await advance(14_999);
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(result.current).toMatchObject({ loading: false, data: { value: 1 } });
  await advance(101);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(result.current.data).toEqual({ value: 2 });

  setVisibility("hidden");
  await advance(120_000);
  expect(fetch).toHaveBeenCalledTimes(2);
  setVisibility("visible");
  FixtureSource.instances[1]?.dispatchEvent(new Event("ready"));
  await advance(200);
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(result.current).toMatchObject({ loading: false, data: { value: 3 } });
});

it("keeps only the page poll active during a stream outage", async () => {
  setupStream();
  const fetch = vi.fn(async () => Response.json({}));
  vi.stubGlobal("fetch", fetch);
  renderHook(() => useResource("/api/me/roster", undefined, { pollIntervalMs: 120_000 }), { wrapper });
  await advance(60_200);
  expect(fetch).toHaveBeenCalledTimes(1);
  await advance(60_000);
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("delays an invalidation while editing and does not replace existing data if an edit starts mid-read", async () => {
  setupStream();
  let finishRefresh!: (response: Response) => void;
  const pending = new Promise<Response>(resolve => { finishRefresh = resolve; });
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ value: 1 }))
    .mockReturnValueOnce(pending).mockResolvedValueOnce(Response.json({ value: 3 }));
  vi.stubGlobal("fetch", fetch);
  const { result, rerender } = renderHook(live => useResource<{ value: number }>("/api/staff/applications/sample", undefined, { live }), {
    initialProps: false, wrapper,
  });
  await advance();
  FixtureSource.instances[0]?.dispatchEvent(new Event("open"));
  FixtureSource.instances[0]?.refresh(["applications"]);
  await advance(10_000);
  expect(fetch).toHaveBeenCalledTimes(1);

  rerender(true);
  await advance(100);
  expect(fetch).toHaveBeenCalledTimes(2);
  rerender(false);
  await act(async () => finishRefresh(Response.json({ value: 2 })));
  expect(result.current.data).toEqual({ value: 1 });
  rerender(true);
  await advance(5_000);
  expect(result.current.data).toEqual({ value: 3 });
});
