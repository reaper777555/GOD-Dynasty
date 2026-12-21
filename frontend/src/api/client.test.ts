import { afterEach, describe, expect, it, vi } from "vitest";
import { apiRequest, getCsrfTokenForTest, jsonMutation, loadCurrentUser, setCsrfToken } from "./client";
import type { MeResponse } from "../types";

const me: MeResponse = {
  ok: true,
  user: { id: "1", display_name: "Player", avatar_url: "" },
  permissions: { member: true, staff: false, leadership: false, economy_admin: false, roles_verified: true },
  balances: { score: 10, wallet: 10 },
  csrf_token: "csrf-token-kept-in-memory-only-1234567890",
  shadow_mode: false,
};

afterEach(() => {
  setCsrfToken(null);
  vi.unstubAllGlobals();
});

describe("API client", () => {
  it("uses same-origin cookies and keeps the CSRF token in memory", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(new Response(JSON.stringify(me), { status: 200, headers: { "Content-Type": "application/json" } }))
      .mockResolvedValueOnce(new Response(JSON.stringify({ ok: true }), { status: 200, headers: { "Content-Type": "application/json" } }));
    vi.stubGlobal("fetch", fetchMock);

    await loadCurrentUser();
    await jsonMutation("/api/shop/purchase", "POST", { item_id: "voice-room-day" });

    expect(getCsrfTokenForTest()).toBe(me.csrf_token);
    const [, mutationInit] = fetchMock.mock.calls[1] as [string, RequestInit];
    const headers = mutationInit.headers as Headers;
    expect(mutationInit.credentials).toBe("same-origin");
    expect(headers.get("X-CSRF-Token")).toBe(me.csrf_token);
    expect(headers.get("Idempotency-Key")).toBeTruthy();
  });

  it("does not add CSRF or idempotency headers to public reads", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(JSON.stringify({ ok: true, items: [] }), { status: 200, headers: { "Content-Type": "application/json" } }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await apiRequest("/api/public/news");

    const [, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    const headers = init.headers as Headers;
    expect(init.credentials).toBe("same-origin");
    expect(headers.has("X-CSRF-Token")).toBe(false);
    expect(headers.has("Idempotency-Key")).toBe(false);
  });
});

it("rejects cross-origin and non-API destinations before sending credentials", async () => {
  const request = vi.fn();
  vi.stubGlobal("fetch", request);
  setCsrfToken("test");
  for (const path of ["https://example.invalid/api/other", "//example.invalid/api/other", "/another-page", "/api/../outside"]) {
    await expect(jsonMutation(path, "POST", {})).rejects.toMatchObject({ status: 400 });
  }
  expect(request).not.toHaveBeenCalled();
});
