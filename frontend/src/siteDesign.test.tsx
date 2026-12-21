import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { setCsrfToken } from "./api/client";
import { testAccount } from "./testAccount";
import { AuthProvider } from "./auth";
import { DashboardPage } from "./pages/MemberPages";
import { SiteDesignSettings } from "./pages/SiteDesignSettings";
import {
  defaultSiteDesign, normalizeSiteDesign, SiteDesignProvider, winterArtwork, winterStarts, type SiteDesign,
} from "./siteDesign";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  setCsrfToken(null);
});

it("normalizes a malformed palette or block order to recognized defaults", () => {
  expect(normalizeSiteDesign({ accent: "'];color:red", seasonal: "__proto__", dashboard_order: ["profile", "profile"] }))
    .toEqual(defaultSiteDesign);
  const normal = normalizeSiteDesign({ accent: "blue", seasonal: "off", onboarding_hint: false,
    dashboard_order: ["raffle", "metrics", "activity", "shortcuts", "profile"] });
  expect(normal).toMatchObject({ accent: "blue", onboarding_hint: false, dashboard_order: [
    "raffle", "metrics", "activity", "shortcuts", "profile",
  ] });
  expect(winterArtwork("auto", winterStarts - 1)).toBe(false);
  expect(winterArtwork("auto", winterStarts)).toBe(true);
  expect(winterArtwork("off", winterStarts)).toBe(false);
  expect(winterArtwork("winter", winterStarts - 1)).toBe(true);
});

it("isolates the draft and publishes or reverts as the design owner with the expected revision", async () => {
  const owner = { ...testAccount, permissions: { ...testAccount.permissions, site_design_admin: true } };
  let current = { design: defaultSiteDesign, revision: 1, can_revert: false };
  const edits: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (path: string, request?: RequestInit) => {
    if (path === "/api/me") return Response.json(owner);
    if (path === "/api/staff/site-design" && request?.method === "PUT") {
      const body = JSON.parse(String(request.body));
      expect(body.revision).toBe(1);
      expect(body.design).toMatchObject({ accent: "gold", seasonal: "off", onboarding_hint: false,
        dashboard_order: ["metrics", "profile", "shortcuts", "activity", "raffle"] });
      expect(new Headers(request.headers).get("X-CSRF-Token")).toBe(owner.csrf_token);
      edits.push("publish");
      current = { design: body.design, revision: 2, can_revert: true };
    } else if (path === "/api/staff/site-design/revert") {
      expect(JSON.parse(String(request?.body))).toEqual({ revision: 2 });
      expect(request?.method).toBe("POST");
      edits.push("revert");
      current = { design: defaultSiteDesign, revision: 3, can_revert: true };
    }
    if (path.endsWith("/site-design") || path.endsWith("/revert")) return Response.json(current);
    throw new Error("Unexpected request " + path);
  }));
  render(<AuthProvider><SiteDesignProvider><SiteDesignSettings /></SiteDesignProvider></AuthProvider>);

  fireEvent.click(await screen.findByRole("radio", { name: "Золотой" }));
  fireEvent.change(screen.getByLabelText("Сезон"), { target: { value: "off" } });
  fireEvent.click(screen.getByRole("checkbox", { name: "Подсказка для кандидата на странице вступления" }));
  fireEvent.click(screen.getByRole("button", { name: "Поднять «Основные показатели»" }));
  expect(document.documentElement.dataset.godAccent).toBe("burgundy");
  const preview = screen.getByRole("region", { name: "Предпросмотр" });
  expect(preview).toHaveAttribute("data-god-accent", "gold");
  expect(within(preview).getByText("Черновик")).toBeVisible();

  fireEvent.click(screen.getByRole("button", { name: "Опубликовать" }));
  expect(await screen.findByText("Оформление опубликовано.")).toBeVisible();
  expect(document.documentElement.dataset.godAccent).toBe("gold");
  fireEvent.click(screen.getByRole("button", { name: "Вернуть предыдущую версию" }));
  expect(edits).toEqual(["publish"]);
  fireEvent.click(screen.getByRole("button", { name: "Вернуть оформление" }));
  expect(await screen.findByText("Предыдущее оформление восстановлено.")).toBeVisible();
  expect(document.documentElement.dataset.godAccent).toBe("burgundy");
  expect(edits).toEqual(["publish", "revert"]);
});

it("does not fetch the owner endpoint for ordinary staff", async () => {
  const fetchMock = vi.fn(async (_path: string) => Response.json({
    ...testAccount, permissions: { ...testAccount.permissions, site_design_admin: false },
  }));
  vi.stubGlobal("fetch", fetchMock);
  render(<AuthProvider><SiteDesignSettings /></AuthProvider>);
  expect(screen.queryByRole("heading", { name: "Оформление сайта" })).not.toBeInTheDocument();
  expect(fetchMock.mock.calls.map(([path]) => path)).toEqual(["/api/me"]);
});

it("uses the published order in the member dashboard document layout", async () => {
  const design: SiteDesign = { ...defaultSiteDesign, dashboard_order: ["raffle", "metrics", "activity", "shortcuts", "profile"] };
  vi.stubGlobal("fetch", vi.fn(async (path: string) => {
    if (path === "/api/me") return Response.json(testAccount);
    if (path === "/api/public/site-design") return Response.json({ design, revision: 1 });
    return new Response("Fixture source unavailable.", { status: 503 });
  }));
  const { container } = render(<MemoryRouter><AuthProvider><SiteDesignProvider><DashboardPage /></SiteDesignProvider></AuthProvider></MemoryRouter>);
  await waitFor(() => expect(container.querySelector(".dashboard-overview")?.firstElementChild).toHaveTextContent("Розыгрыши"));
  // The download panel belongs to shortcuts and mounts after its own request.
  await screen.findByRole("heading", { name: "TradeHelper" });
  const groups = [...container.querySelector(".dashboard-overview")!.children];
  expect(groups[0]).toHaveTextContent("Розыгрыши");
  expect(groups[1]).toHaveAttribute("aria-label", "Основные показатели");
  expect(groups[2]).toHaveTextContent("Активность");
  expect(groups[3]).toHaveAttribute("aria-label", "Быстрые переходы");
  expect(groups[4]).toHaveTextContent("TradeHelper");
  expect(groups[5]).toHaveTextContent("Личный кабинет");
});
