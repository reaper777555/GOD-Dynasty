import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { testAccount } from "../testAccount";
import { AuthProvider } from "../auth";
import { ApplicationCooldownSettings } from "./ApplicationCooldownSettings";

const path = "/api/staff/applications/cooldown";
const initial = { enabled: true, duration_hours: 168, revision: "a".repeat(64) };

function fixture(allowed: boolean, handle: (init?: RequestInit) => Promise<Response> | Response) {
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url === "/api/me") return Response.json({ ...testAccount, permissions: { ...testAccount.permissions,
      application_decisions: true, application_cooldown_admin: allowed } });
    if (url === path) return handle(init);
    throw new Error(`Unexpected request ${url}`);
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

function update(init?: RequestInit) {
  return { body: JSON.parse(String(init?.body)), key: new Headers(init?.headers).get("Idempotency-Key") };
}

async function openSettings() {
  fireEvent.click(await screen.findByRole("button", { name: "Повторная подача" }));
  return screen.findByLabelText("Время ожидания, часов");
}

describe("application retry policy", () => {
  afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

  it("does not request settings for a recruiter without the policy permission", async () => {
    const fetchMock = fixture(false, () => { throw new Error("Recruiter should not access cooldown settings"); });
    render(<AuthProvider><ApplicationCooldownSettings /></AuthProvider>);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledWith("/api/me", expect.anything()));
    expect(screen.queryByRole("button", { name: "Повторная подача" })).not.toBeInTheDocument();
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/api/me"]);
  });

  it("loads only on demand and preserves the configured duration when disabled", async () => {
    const writes: ReturnType<typeof update>[] = [];
    const fetchMock = fixture(true, init => {
      if (init?.method !== "PUT") return Response.json({ ok: true, cooldown: initial });
      writes.push(update(init));
      return Response.json({ ok: true, cooldown: { ...initial, enabled: false, revision: "b".repeat(64) } });
    });
    render(<AuthProvider><ApplicationCooldownSettings /></AuthProvider>);
    await screen.findByRole("button", { name: "Повторная подача" });
    expect(fetchMock.mock.calls.map(([url]) => url)).toEqual(["/api/me"]);
    const duration = await openSettings();
    expect(duration).toHaveValue(168);
    expect(screen.getByText("Сейчас действует ожидание 7 дней (168 ч).")).toBeVisible();
    fireEvent.change(duration, { target: { value: "96" } });
    fireEvent.click(screen.getByRole("checkbox", { name: "Ограничивать повторную подачу" }));
    expect(duration).toBeDisabled();
    expect(duration).toHaveValue(168);
    fireEvent.click(screen.getByRole("button", { name: "Сохранить правило" }));
    expect(await screen.findByText("Правило повторной подачи сохранено.")).toBeVisible();
    expect(writes).toHaveLength(1);
    expect(writes[0].body).toEqual({ enabled: false, duration_hours: 168, expected_revision: initial.revision });
    expect(writes[0].key).toMatch(/^[0-9a-f-]{36}$/);
  });

  it("retains the edited duration on a conflict and uses the reviewed new revision", async () => {
    const revision = "b".repeat(64);
    const writes: ReturnType<typeof update>[] = [];
    fixture(true, init => {
      if (init?.method !== "PUT") return Response.json({ ok: true, cooldown: writes.length ? { ...initial, revision, duration_hours: 96 } : initial });
      writes.push(update(init));
      if (writes.length === 1) return new Response("Конфликт", { status: 409 });
      return Response.json({ ok: true, cooldown: { ...initial, duration_hours: 72, revision: "c".repeat(64) } });
    });
    render(<AuthProvider><ApplicationCooldownSettings /></AuthProvider>);
    const duration = await openSettings();
    fireEvent.change(duration, { target: { value: "72" } });
    const save = screen.getByRole("button", { name: "Сохранить правило" });
    fireEvent.click(save);
    expect(await screen.findByText(/Ваш ввод остался в форме/)).toBeVisible();
    expect(duration).toHaveValue(72);
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Загрузить действующее правило" }));
    expect(await screen.findByText("Сейчас действует ожидание 4 дня (96 ч).")).toBeVisible();
    expect(duration).toHaveValue(72);
    fireEvent.click(save);
    expect(await screen.findByText("Правило повторной подачи сохранено.")).toBeVisible();
    expect(writes[1].body).toEqual({ enabled: true, duration_hours: 72, expected_revision: revision });
    expect(writes[1].key).not.toBe(writes[0].key);
  });

  it("uses the original request after a lost response and confirms only the accepted policy", async () => {
    const writes: ReturnType<typeof update>[] = [];
    fixture(true, init => {
      if (init?.method !== "PUT") return Response.json({ ok: true, cooldown: initial });
      writes.push(update(init));
      if (writes.length === 1) throw new TypeError("Failed to fetch");
      return Response.json({ ok: true, cooldown: { ...initial, duration_hours: 12, revision: "b".repeat(64) } });
    });
    render(<AuthProvider><ApplicationCooldownSettings /></AuthProvider>);
    const duration = await openSettings();
    fireEvent.change(duration, { target: { value: "12" } });
    fireEvent.click(screen.getByRole("button", { name: "Сохранить правило" }));
    expect(await screen.findByText(/Сохранение пока не подтверждено/)).toBeVisible();
    expect(duration).toBeDisabled();
    expect(screen.queryByText("Правило повторной подачи сохранено.")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Повторить сохранение" }));
    expect(await screen.findByText("Правило повторной подачи сохранено.")).toBeVisible();
    expect(writes).toHaveLength(2);
    expect(writes[1]).toEqual(writes[0]);
  });
});
