import { FeaturesContext } from "../features";
import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { AuthProvider, useAuth } from "../auth";
import type { LeaderboardRow, Period } from "../types";
import { LeaderboardPage } from "./LeaderboardPage";

const profile = Response.json({ user: { id: "42" }, csrf_token: "test-csrf", permissions: { member: true, roles_verified: true } });
const periodResponse = (period: Period, rows: LeaderboardRow[]) => Response.json({ ok: true, period, rows });

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it("uses verified nicknames and retains a readable fallback for missing profiles or avatars", async () => {
  const avatar = "https://cdn.discordapp.com/avatars/42/example.webp";
  vi.stubGlobal("fetch", vi.fn(async (request: string) => request === "/api/me" ? profile.clone() : periodResponse("7d", [
    { rank: 1, display_name: "Player GOD", avatar_url: avatar, score: 71, profile_state: "available" },
    { rank: 2, display_name: "Участник 1234", avatar_url: "", score: 58 },
    { rank: 3, display_name: null, avatar_url: "", score: 49, profile_state: "unavailable" },
  ])));
  const { container } = render(<AuthProvider><LeaderboardPage /></AuthProvider>);

  const ranking = await screen.findByRole("table", { name: "Места и баллы активности" });
  expect(within(ranking).getByRole("columnheader", { name: "Баллы" })).toBeInTheDocument();
  expect(within(ranking).getByRole("rowheader", { name: "Player GOD" })).toBeInTheDocument();
  expect(within(ranking).getByRole("cell", { name: "71" })).toBeInTheDocument();
  expect(within(ranking).getAllByRole("rowheader", { name: "Профиль недоступен" })).toHaveLength(2);
  expect(screen.queryByText("Участник 1234")).not.toBeInTheDocument();

  const image = container.querySelector("img")!;
  expect(image).toHaveAttribute("src", avatar);
  fireEvent.error(image);
  expect(container.querySelector("img")).toBeNull();
  expect(within(ranking).getByRole("rowheader", { name: "Player GOD" })).toBeInTheDocument();
});

it("keeps hidden identities absent from the table and offers a return to the rating after login", async () => {
  const imageUrl = "https://cdn.discordapp.com/avatars/42/must-not-load.webp";
  vi.stubGlobal("fetch", vi.fn(async (request: string) => request === "/api/me"
    ? Response.json({ ok: false }, { status: 401 })
    : periodResponse("7d", [{ rank: 1, display_name: "Hidden name", avatar_url: imageUrl, score: 9, profile_state: "hidden" }])));
  const { container } = render(<FeaturesContext.Provider value={{ discord: true, market: false, servers: false }}>
    <AuthProvider><LeaderboardPage /></AuthProvider>
  </FeaturesContext.Provider>);

  expect(await screen.findByRole("rowheader", { name: "Скрытый профиль" })).toBeInTheDocument();
  expect(screen.queryByText("Hidden name")).not.toBeInTheDocument();
  expect(container.querySelector("img")).toBeNull();
  expect(screen.getByRole("link", { name: "Войдите через Discord, чтобы увидеть ники" }))
    .toHaveAttribute("href", "/oauth/start?return_to=%2Fleaderboard");
});

it.each([
  { member: false, roles_verified: true },
  { member: true, roles_verified: false },
])("redacts the open leaderboard when current permissions are %j", async (restricted) => {
  const avatar = "https://cdn.discordapp.com/avatars/42/example.webp";
  const row = { rank: 1, display_name: "Player GOD", avatar_url: avatar, score: 71, profile_state: "available" } as const;
  let permissions = { member: true, roles_verified: true };
  let allowPoll!: (response: Response) => void;
  const delayedReply = new Promise<Response>(resolve => { allowPoll = resolve; });
  const ranking = vi.fn<() => Promise<Response>>()
    .mockResolvedValueOnce(periodResponse("7d", [row]))
    .mockReturnValueOnce(delayedReply)
    .mockResolvedValueOnce(periodResponse("7d", [{ ...row, display_name: "Player обновлён" }]));
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/me"
    ? Response.json({ user: { id: "42" }, csrf_token: "test-csrf", permissions })
    : ranking()));

  function RefreshableLeaderboard() {
    const { refresh } = useAuth();
    return <><button onClick={() => void refresh()}>Проверить роли</button><LeaderboardPage /></>;
  }

  const { container } = render(<AuthProvider><RefreshableLeaderboard /></AuthProvider>);
  expect(await screen.findByRole("rowheader", { name: "Player GOD" })).toBeInTheDocument();
  expect(container.querySelector("img")).toHaveAttribute("src", avatar);

  permissions = restricted;
  fireEvent.click(screen.getByRole("button", { name: "Проверить роли" }));
  expect(await screen.findByText("Загружаем рейтинг")).toBeInTheDocument();
  expect(screen.queryByText("Player GOD")).not.toBeInTheDocument();
  expect(container.querySelector("img")).toBeNull();

  await act(async () => allowPoll(periodResponse("7d", [row])));
  expect(await screen.findByRole("rowheader", { name: "Скрытый профиль" })).toBeInTheDocument();
  expect(screen.getByRole("cell", { name: "71" })).toBeInTheDocument();
  expect(screen.queryByText("Player GOD")).not.toBeInTheDocument();
  expect(container.querySelector("img")).toBeNull();

  permissions = { member: true, roles_verified: true };
  fireEvent.click(screen.getByRole("button", { name: "Проверить роли" }));
  expect(await screen.findByRole("rowheader", { name: "Player обновлён" })).toBeInTheDocument();
  expect(ranking).toHaveBeenCalledTimes(3);
});

it("keeps results in the selected period when an earlier request resolves late", async () => {
  let finishWeek!: (response: Response) => void;
  const week = new Promise<Response>((resolve) => { finishWeek = resolve; });
  const requests = vi.fn(async (request: string) => {
    if (request === "/api/me") return profile.clone();
    if (request.endsWith("7d")) return week;
    if (request.endsWith("30d")) return periodResponse("30d", [
      { rank: 1, display_name: "Месяц", avatar_url: "", score: 31 },
    ]);
    return periodResponse("all", []);
  });
  vi.stubGlobal("fetch", requests);
  render(<AuthProvider><LeaderboardPage /></AuthProvider>);

  await vi.waitFor(() => expect(requests).toHaveBeenCalledWith("/api/public/leaderboard?period=7d", expect.any(Object)));
  const month = screen.getByRole("button", { name: "30 дней" });
  fireEvent.click(month);
  expect(month).toHaveAttribute("aria-pressed", "true");
  expect(await screen.findByRole("rowheader", { name: "Месяц" })).toBeInTheDocument();

  await act(async () => finishWeek(periodResponse("7d", [{ rank: 1, display_name: "Неделя", avatar_url: "", score: 7 }])));
  expect(screen.queryByText("Неделя")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "За всё время" }));
  expect(await screen.findByText("Нет результатов за этот период")).toBeInTheDocument();
});

it("shows provisional activity even for an empty period, with its last calculation in Moscow time", async () => {
  const calculatedAt = "2026-11-30T18:06:00Z";
  const requests = vi.fn(async (request: string) => request === "/api/me" ? profile.clone() : Response.json({
    ok: true, period: "7d", rows: [], live: { activity_date: "2026-11-30", calculated_at: calculatedAt },
  }));
  vi.stubGlobal("fetch", requests);
  const { container } = render(<AuthProvider><LeaderboardPage /></AuthProvider>);

  expect(await screen.findByText(/Активность за сегодня учитывается по мере начисления баллов/)).toBeInTheDocument();
  expect(screen.getByText("Нет результатов за этот период")).toBeInTheDocument();
  expect(container.querySelector("time")).toHaveAttribute("datetime", calculatedAt);
  expect(container.querySelector("time")).toHaveTextContent("21:06 МСК");
  expect(requests).toHaveBeenCalledWith("/api/public/leaderboard?period=7d", expect.objectContaining({ cache: "no-store" }));
});
