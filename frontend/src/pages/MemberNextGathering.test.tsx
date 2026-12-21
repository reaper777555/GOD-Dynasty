import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setCsrfToken } from "../api/client";
import { MemberNextGathering } from "./MemberNextGathering";

const gathering = {
  id: "a".repeat(32), title: "Сбор на банк", starts_at: "2030-12-03T17:45:00Z", location: "Склад №5",
  voice_url: "https://discord.com/channels/123456/456789", voice_name: "Капт 1",
  announcement_url: "https://discord.com/channels/123456/789123/123789",
  publication_revision: 3, response: "going", can_respond: true, needs_binding: false,
};

describe("member gatherings", () => {
  afterEach(() => { cleanup(); setCsrfToken(null); vi.unstubAllGlobals(); });

  it("only explains the official result for an automatic capture alongside an ordinary gathering", async () => {
    const capture = { ...gathering, id: "c".repeat(32), title: "Капт", auto_capture: true, awaiting_result: true };
    vi.stubGlobal("fetch", vi.fn(async () => Response.json({ current: capture, upcoming: gathering })));
    render(<MemoryRouter><MemberNextGathering /></MemoryRouter>);
    const current = within(await screen.findByRole("article", { name: "Капт" }));
    expect(current.getByText("Участие зачтётся по итогу Majestic.")).toBeVisible();
    expect(current.queryByRole("button")).toBeNull();
    expect(current.queryByRole("link")).toBeNull();
    const upcoming = within(screen.getByRole("article", { name: gathering.title }));
    expect(upcoming.getByRole("button", { name: "Буду" })).toBeVisible();
    expect(upcoming.getByRole("link", { name: /Капт 1/ })).toHaveAttribute("href", gathering.voice_url);
  });

  it("shows the current Discord answer and updates the same response with CSRF", async () => {
    let response = gathering.response;
    setCsrfToken("member-token");
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      if (init.method === "GET") return Response.json({ current: null, upcoming: { ...gathering, response } });
      response = JSON.parse(String(init.body)).response;
      return Response.json({ response });
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<MemoryRouter><MemberNextGathering /></MemoryRouter>);

    expect(await screen.findByText("Сбор на банк")).toBeVisible();
    expect(screen.getByText(/20:45 МСК/)).toBeVisible();
    expect(screen.getByText("Склад №5")).toBeVisible();
    expect(screen.getByRole("link", { name: "Объявление в Discord" })).toHaveAttribute("href", gathering.announcement_url);
    expect(screen.getByRole("link", { name: /Капт 1/ })).toHaveAttribute("href", gathering.voice_url);
    expect(screen.getByRole("button", { name: "Буду" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(screen.getByRole("button", { name: "Опоздаю" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "Опоздаю" })).toHaveAttribute("aria-pressed", "true"));
    expect(screen.getByText("Ответ сохранён.")).toBeVisible();
    const [url, request] = fetchMock.mock.calls.find(([, init]) => init.method === "PUT")!;
    expect(url).toBe(`/api/me/gatherings/${gathering.id}/rsvp`);
    expect(new Headers(request.headers).get("X-CSRF-Token")).toBe("member-token");
    expect(JSON.parse(String(request.body))).toEqual({ response: "late", publication_revision: 3 });
  });

  it("refreshes when an old version is closed during a reply", async () => {
    let open = true;
    vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => {
      if (init.method === "GET") return Response.json({ current: open ? gathering : null, upcoming: null });
      open = false;
      return Response.json({ error: "Сбор уже закрыт" }, { status: 409 });
    }));
    render(<MemoryRouter><MemberNextGathering /></MemoryRouter>);
    fireEvent.click(await screen.findByRole("button", { name: "Не смогу" }));
    expect(await screen.findByText("Сборов пока нет.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Буду" })).not.toBeInTheDocument();
  });

  it("keeps the current and upcoming gathering's voice and RSVP separate", async () => {
    const current = {
      ...gathering, id: "b".repeat(32), title: "Оборона", starts_at: "2030-12-03T17:30:00Z",
      voice_url: "https://discord.com/channels/123456/654321", voice_name: "Капт 2", response: "late",
      publication_revision: 1,
    };
    const request = vi.fn(async (url: string, init: RequestInit) => {
      if (init.method === "GET") return Response.json({ current, upcoming: gathering });
      const { response } = JSON.parse(String(init.body));
      expect(url).toBe(`/api/me/gatherings/${current.id}/rsvp`);
      current.response = response;
      return Response.json({ response });
    });
    vi.stubGlobal("fetch", request);
    render(<MemoryRouter><MemberNextGathering /></MemoryRouter>);

    const ongoing = within(await screen.findByRole("article", { name: "Оборона" }));
    const upcoming = within(screen.getByRole("article", { name: "Сбор на банк" }));
    expect(ongoing.getByText("Идёт сейчас")).toBeVisible();
    expect(upcoming.getByText("Следующий сбор")).toBeVisible();
    expect(ongoing.getByRole("link", { name: /Капт 2/ })).toHaveAttribute("href", current.voice_url);
    expect(upcoming.getByRole("link", { name: /Капт 1/ })).toHaveAttribute("href", gathering.voice_url);
    expect(ongoing.getByRole("button", { name: "Опоздаю" })).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(ongoing.getByRole("button", { name: "Не смогу" }));
    await waitFor(() => expect(ongoing.getByRole("button", { name: "Не смогу" })).toHaveAttribute("aria-pressed", "true"));
    expect(upcoming.getByRole("button", { name: "Буду" })).toHaveAttribute("aria-pressed", "true");
    const [, payload] = request.mock.calls.find(([, init]) => init.method === "PUT")!;
    expect(JSON.parse(String(payload.body))).toEqual({ response: "declined", publication_revision: 1 });
  });
});
