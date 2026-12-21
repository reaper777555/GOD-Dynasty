import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { AuthProvider } from "./auth";
import { FeaturesContext, FeaturesProvider } from "./features";
import { LandingPage } from "./pages/PublicPages";
import { JoinPage } from "./pages/JoinPage";
import { MarketplacePage } from "./pages/marketplace/MarketplacePage";

afterEach(() => {
  cleanup();
  delete document.documentElement.dataset.services;
  vi.unstubAllGlobals();
});

it("uses local tools on a clean installation and skips disconnected requests", async () => {
  const request = vi.fn(async (path: string) => {
    if (path === "/api/public/features") return Response.json({ ok: true, discord: false, servers: false, market: false });
    if (path === "/api/public/news") return Response.json({ ok: true, items: [] });
    throw new Error("Unconfigured service requested");
  });
  vi.stubGlobal("fetch", request);
  const { container } = render(<FeaturesProvider><AuthProvider><MemoryRouter>
    <LandingPage /><JoinPage /><MarketplacePage />
  </MemoryRouter></AuthProvider></FeaturesProvider>);
  expect(await screen.findByText("Инструменты игрока")).toBeVisible();
  expect(screen.getByText(/Приём заявок пока закрыт/)).toBeVisible();
  expect(screen.getByText(/Источник цен пока не подключён/)).toBeVisible();
  expect(screen.queryByText("Повторить")).not.toBeInTheDocument();
  expect(container.querySelector('a[href^="/oauth/"], #game-servers, .game-monitor, .market-shell')).toBeNull();
  expect(container.querySelector('a[href="/capture-map"]')).not.toBeNull();
  await waitFor(() => expect(request).toHaveBeenCalledWith("/api/public/news", expect.anything()));
  expect(request.mock.calls.map(([url]) => url)).toEqual(["/api/public/features", "/api/public/news"]);
});

it("offers the market even when Discord and monitoring are independent and disabled", async () => {
  vi.stubGlobal("fetch", async () => Response.json({ ok: true, items: [{ slug: "first", title: "Новый выпуск" }] }));
  const { container } = render(<FeaturesContext.Provider value={{ discord: false, servers: false, market: true }}>
    <AuthProvider><MemoryRouter><LandingPage /></MemoryRouter></AuthProvider>
  </FeaturesContext.Provider>);
  expect(screen.getByRole("link", { name: "Маркетплейс" })).toHaveAttribute("href", "/marketplace");
  expect(await screen.findByRole("link", { name: "Новый выпуск" })).toHaveAttribute("href", "/news/first");
  expect(container.querySelector('a[href^="/oauth/"]')).toBeNull();
});

it("keeps configured Discord admission available when monitoring is off", async () => {
  const request = vi.fn(async (path: string) => path === "/api/me"
    ? Response.json({ ok: false }, { status: 401 })
    : Response.json({ ok: true, invite_url: null, channel_url: null }));
  vi.stubGlobal("fetch", request);
  render(<FeaturesContext.Provider value={{ discord: true, servers: false, market: false }}>
    <AuthProvider><MemoryRouter><JoinPage /></MemoryRouter></AuthProvider>
  </FeaturesContext.Provider>);
  expect(await screen.findByRole("link", { name: /Войти через Discord/ })).toHaveAttribute("href", "/oauth/start?return_to=%2Fjoin");
  expect(await screen.findByRole("button", { name: "Повторить" })).toHaveClass("button--secondary");
});
