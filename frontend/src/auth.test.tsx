import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "./auth";
import { getCsrfTokenForTest, setCsrfToken } from "./api/client";

class FixtureEventSource extends EventTarget {
  static opened: FixtureEventSource[] = [];

  constructor(readonly url: string) {
    super();
    FixtureEventSource.opened.push(this);
  }

  close() {}
}

const advance = (delay = 0) => act(async () => { await vi.advanceTimersByTimeAsync(delay); });
const account = (csrfToken: string, permissions = {}, balances = { score: 0, wallet: 0 }) => Response.json({
  ok: true, user: { id: "42" }, csrf_token: csrfToken,
  permissions: { member: true, staff: false, leadership: false, economy_admin: false, roles_verified: true, ...permissions },
  balances,
});
const broadcast = (source: FixtureEventSource, ...topics: string[]) => source.dispatchEvent(
  new MessageEvent("refresh", { data: JSON.stringify({ topics }) }),
);

afterEach(() => {
  cleanup();
  FixtureEventSource.opened = [];
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  vi.useRealTimers();
  setCsrfToken(null);
});

it("changes active permissions on a private access event and revalidates after reconnect", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FixtureEventSource);
  vi.spyOn(Math, "random").mockReturnValue(0);
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");

  let agent = false;
  const fetch = vi.fn(async (_url: string) => Response.json({
    user: { id: "42" },
    permissions: { member: true, staff: agent, leadership: agent, economy_admin: agent, tech_support_agent: agent, roles_verified: true },
    csrf_token: "fixture",
  }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useAuth, { wrapper: AuthProvider });
  await advance();
  expect(result.current.me?.permissions.staff).toBe(false);

  const first = FixtureEventSource.opened[0]!;
  first.dispatchEvent(new Event("open"));
  await advance();
  agent = true;
  first.dispatchEvent(new MessageEvent("refresh", { data: JSON.stringify({ topics: ["discord_access"] }) }));
  await advance();
  expect(result.current.me?.permissions.tech_support_agent).toBe(true);
  expect(FixtureEventSource.opened).toHaveLength(1);

  agent = false;
  first.dispatchEvent(new MessageEvent("refresh", { data: JSON.stringify({ topics: ["discord_access"] }) }));
  await advance();
  expect(result.current.me?.permissions.staff).toBe(false);

  first.dispatchEvent(new Event("error"));
  agent = true;
  await advance(3_000);
  FixtureEventSource.opened[1]!.dispatchEvent(new Event("open"));
  await advance();
  expect(result.current.me?.permissions.leadership).toBe(true);
  expect(fetch.mock.calls.every(([url]) => url === "/api/me")).toBe(true);
});

it("refreshes both balances on the open stream and coalesces closely spaced economy events", async () => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "setInterval", "clearInterval", "performance"] });
  vi.stubGlobal("EventSource", FixtureEventSource);
  vi.spyOn(Math, "random").mockReturnValue(0);
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  let balances = { score: 0, wallet: 0 };
  const fetch = vi.fn(async () => account("current", {}, balances));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useAuth, { wrapper: AuthProvider });
  await advance();
  const source = FixtureEventSource.opened[0];
  source.dispatchEvent(new Event("open"));
  await advance();

  balances = { score: 58, wallet: 58 };
  broadcast(source, "economy");
  await advance();
  expect(result.current.me?.balances).toEqual(balances);
  expect(fetch).toHaveBeenCalledTimes(3);

  balances = { score: 60, wallet: 10 };
  broadcast(source, "economy");
  broadcast(source, "economy");
  await advance(4_999);
  expect(result.current.me?.balances.wallet).toBe(58);
  await advance(1);
  expect(result.current.me?.balances).toEqual(balances);
  expect(fetch).toHaveBeenCalledTimes(4);
  expect(FixtureEventSource.opened).toHaveLength(1);
});

it.each([200, 401])("lets a pending access check finish before handling economy changes (%s)", async (status) => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FixtureEventSource);
  vi.spyOn(Math, "random").mockReturnValue(0);
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  let finishAccess!: (response: Response) => void;
  const access = new Promise<Response>(resolve => { finishAccess = resolve; });
  const permissions = { member: false, staff: true, tech_support_agent: true };
  const fetch = vi.fn<(_url: string, _init: RequestInit) => Promise<Response>>()
    .mockResolvedValueOnce(account("initial"))
    .mockResolvedValueOnce(account("connected"))
    .mockReturnValueOnce(access)
    .mockResolvedValueOnce(account("fresh", permissions, { score: 55, wallet: 5 }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useAuth, { wrapper: AuthProvider });
  await advance();
  const source = FixtureEventSource.opened[0];
  source.dispatchEvent(new Event("open"));
  await advance();
  broadcast(source, "discord_access");
  await advance();
  broadcast(source, "economy");
  await advance();

  expect(fetch).toHaveBeenCalledTimes(3);
  expect(fetch.mock.calls[2][1].signal?.aborted).toBe(false);
  finishAccess(status === 200 ? account("access", permissions) : Response.json({ error: "Войдите" }, { status }));
  await advance();

  if (status === 401) {
    expect(result.current.status).toBe("anonymous");
    expect(result.current.me).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(3);
    return;
  }
  expect(result.current.me?.permissions.tech_support_agent).toBe(true);
  expect(result.current.me?.permissions.member).toBe(false);
  expect(result.current.me?.balances).toEqual({ score: 55, wallet: 5 });
  expect(fetch).toHaveBeenCalledTimes(4);
});

it("limits the initial identity request even when it ignores abort and then retries automatically", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FixtureEventSource);
  vi.spyOn(Math, "random").mockReturnValue(0);
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const fetch = vi.fn<(_url: string, _init: RequestInit) => Promise<Response>>()
    .mockImplementationOnce(() => new Promise(() => {}))
    .mockResolvedValueOnce(account("verified"));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useAuth, { wrapper: AuthProvider });
  const stalled = fetch.mock.calls[0][1].signal;

  await advance(11_999);
  expect(result.current.status).toBe("loading");
  await advance(1);
  expect(stalled?.aborted).toBe(true);
  expect(result.current.status).toBe("error");
  expect(result.current.error).toMatch(/Попробуем снова автоматически/);
  expect(getCsrfTokenForTest()).toBeNull();

  await advance(15_000);
  expect(fetch).toHaveBeenCalledTimes(2);
  expect(result.current.status).toBe("authenticated");
  expect(result.current.me?.permissions.member).toBe(true);
  expect(getCsrfTokenForTest()).toBe("verified");
});

it("settles a superseded identity refresh and prevents its late result replacing current permissions or CSRF", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FixtureEventSource);
  let finishObsolete!: (response: Response) => void;
  const obsoleteResponse = new Promise<Response>(resolve => { finishObsolete = resolve; });
  const fetch = vi.fn<(_url: string, _init: RequestInit) => Promise<Response>>()
    .mockResolvedValueOnce(account("initial"))
    .mockReturnValueOnce(obsoleteResponse)
    .mockResolvedValueOnce(account("current", { member: false, staff: true, tech_support_agent: true }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useAuth, { wrapper: AuthProvider });
  await advance();

  let obsoleteRefresh!: Promise<void>;
  act(() => { obsoleteRefresh = result.current.refresh(); });
  let settled = false;
  void obsoleteRefresh.then(() => { settled = true; });
  await act(async () => { await result.current.refresh(); });
  expect(settled).toBe(true);
  expect(fetch.mock.calls[1][1].signal?.aborted).toBe(true);
  expect(result.current.me?.permissions.member).toBe(false);
  expect(result.current.me?.permissions.tech_support_agent).toBe(true);

  finishObsolete(account("obsolete"));
  await advance(12_000);
  expect(result.current.status).toBe("authenticated");
  expect(result.current.me?.permissions.member).toBe(false);
  expect(getCsrfTokenForTest()).toBe("current");
});

it("clears old family access on a timed-out role check and recovers as a verified candidate", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FixtureEventSource);
  vi.spyOn(Math, "random").mockReturnValue(0);
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const fetch = vi.fn<(_url: string, _init: RequestInit) => Promise<Response>>()
    .mockResolvedValueOnce(account("initial"))
    .mockResolvedValueOnce(account("connected"))
    .mockImplementationOnce(() => new Promise(() => {}))
    .mockResolvedValueOnce(account("candidate", { member: false, support_static_only: true }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useAuth, { wrapper: AuthProvider });
  await advance();
  const source = FixtureEventSource.opened[0];
  source.dispatchEvent(new Event("open"));
  await advance();
  source.dispatchEvent(new MessageEvent("refresh", { data: JSON.stringify({ topics: ["discord_access"] }) }));
  await advance();
  expect(result.current.me?.permissions.member).toBe(true);

  await advance(12_000);
  expect(result.current.status).toBe("error");
  expect(result.current.me).toBeNull();
  expect(getCsrfTokenForTest()).toBeNull();
  await advance(15_000);
  expect(result.current.status).toBe("authenticated");
  expect(result.current.me?.permissions.member).toBe(false);
  expect(result.current.me?.permissions.support_static_only).toBe(true);
  expect(result.current.me?.permissions.roles_verified).toBe(true);
});

it("leaves an expired session anonymous instead of retrying it as a connection failure", async () => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FixtureEventSource);
  const fetch = vi.fn<(_url: string, _init: RequestInit) => Promise<Response>>()
    .mockResolvedValueOnce(account("initial"))
    .mockResolvedValueOnce(Response.json({ error: "Войдите через Discord" }, { status: 401 }));
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useAuth, { wrapper: AuthProvider });
  await advance();
  await act(async () => { await result.current.refresh(); });
  await advance(60_000);
  expect(result.current.status).toBe("anonymous");
  expect(result.current.error).toBeNull();
  expect(getCsrfTokenForTest()).toBeNull();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it.each([200, 401])("keeps the connection error visible until a retry resolves with %s", async (status) => {
  vi.useFakeTimers();
  vi.stubGlobal("EventSource", FixtureEventSource);
  const message = "Проверка сессии временно недоступна.";
  let finishRetry!: (response: Response) => void;
  const retry = new Promise<Response>((resolve) => { finishRetry = resolve; });
  const fetch = vi.fn<(_url: string, _init: RequestInit) => Promise<Response>>()
    .mockResolvedValueOnce(Response.json({ error: message }, { status: 503 }))
    .mockReturnValueOnce(retry);
  vi.stubGlobal("fetch", fetch);
  const { result } = renderHook(useAuth, { wrapper: AuthProvider });
  await advance();

  expect(result.current.error).toBe(message);
  act(() => { void result.current.refresh(); });
  expect(result.current.status).toBe("error");
  expect(result.current.error).toBe(message);
  expect(result.current.me).toBeNull();

  finishRetry(status === 200 ? account("recovered") : Response.json({}, { status }));
  await advance();
  expect(result.current.status).toBe(status === 200 ? "authenticated" : "anonymous");
  expect(result.current.error).toBeNull();
});

it("clears identity deadlines when the provider unmounts with an uncooperative request", async () => {
  vi.useFakeTimers();
  const fetch = vi.fn<(_url: string, _init: RequestInit) => Promise<Response>>(() => new Promise(() => {}));
  vi.stubGlobal("fetch", fetch);
  const { unmount } = renderHook(useAuth, { wrapper: AuthProvider });
  const signal = fetch.mock.calls[0][1].signal;
  expect(vi.getTimerCount()).toBe(1);
  unmount();
  await advance();
  expect(signal?.aborted).toBe(true);
  expect(vi.getTimerCount()).toBe(0);
});
