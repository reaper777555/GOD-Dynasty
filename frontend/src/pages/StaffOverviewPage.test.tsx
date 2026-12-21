import { cleanup, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { testAccount } from "../testAccount";
import { AuthProvider } from "../auth";
import { StaffOverviewPage } from "./StaffOverviewPage";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each([false, true])("shows only the available staff workflows for leadership=%s", async (leadership) => {
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/staff/overview" ? Response.json({
    as_of: 45_000, queues: [],
  }) : Response.json({
    ...testAccount,
    permissions: { ...testAccount.permissions, leadership, economy_admin: leadership, superadmin: false, task_board: leadership },
  })));
  render(<MemoryRouter><AuthProvider><StaffOverviewPage /></AuthProvider></MemoryRouter>);
  const shortcuts = within(await screen.findByRole("region", { name: "Быстрые переходы" }));
  expect(shortcuts.getByRole("link", { name: /Заявки/ })).toHaveAttribute("href", "/staff/applications");
  for (const label of [/Задачи команды/, /Обращения в поддержку/, /Сборы/]) {
    if (leadership) expect(shortcuts.getByRole("link", { name: label })).toBeVisible();
    else expect(shortcuts.queryByRole("link", { name: label })).not.toBeInTheDocument();
  }
  const system = within(screen.getByRole("region", { name: "Система" }));
  expect(system.getByRole("link", { name: "Уведомления" })).toHaveAttribute("href", "/staff/notifications");
  expect(system.getByRole("link", { name: "Настройки" })).toHaveAttribute("href", "/staff/settings");
});

it("shows the server total, waiting time and exact link for an authorized queue", async () => {
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/staff/overview" ? Response.json({
    as_of: 45_000,
    queues: [{
      id: "unassigned_applications",
      total: 8,
      items: [{
        id: "fixture", title: "Кандидат GOD", assignee: null, wait_since: 41_400,
        href: "/staff/applications?application=fixture", note: null,
      }],
    }],
  }) : Response.json(testAccount)));
  render(<MemoryRouter><AuthProvider><StaffOverviewPage /></AuthProvider></MemoryRouter>);
  const queue = within(await screen.findByRole("region", { name: "Заявки без ответственного 8" }));
  expect(queue.getByRole("link", { name: /Кандидат GOD/ })).toHaveAttribute("href", "/staff/applications?application=fixture");
  expect(queue.getByText("1 ч")).toBeVisible();
  expect(queue.getByText("Ответственный не назначен")).toBeVisible();
  expect(screen.queryByRole("region", { name: /Проверки выходов/ })).not.toBeInTheDocument();
});

it("shows the delivery reason, Moscow retry time, and exact case link", async () => {
  const now = Date.UTC(2026, 11, 2, 4, 10) / 1000;
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/staff/overview" ? Response.json({
    as_of: now,
    queues: [{ id: "application_cards", total: 1, items: [{
      id: "fixture", title: "Заявка в семью", assignee: null, wait_since: now - 480,
      href: "/staff/applications?application=fixture", note: "Создание карточки в Discord не подтверждено",
      retry_at: now + 180,
    }] }],
  }) : Response.json(testAccount)));
  render(<MemoryRouter><AuthProvider><StaffOverviewPage /></AuthProvider></MemoryRouter>);
  const queue = within(await screen.findByRole("region", { name: "Карточки заявок в Discord 1" }));
  const link = queue.getByRole("link", { name: /Заявка в семью/ });
  expect(link).toHaveAttribute("href", "/staff/applications?application=fixture");
  expect(link).toHaveTextContent("Создание карточки в Discord не подтверждено");
  expect(link).toHaveTextContent("8 мин");
  expect(link).toHaveTextContent(/07:13 МСК/);
});

it("shows a confirmed FQ conflict for a returning applicant and links to the existing application for review", async () => {
  const href = "/staff/applications?application=return-app-42";
  const note = "Повторная заявка отклонена. В Discord есть FQ";
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/staff/overview" ? Response.json({
    as_of: 45_000,
    queues: [{ id: "departure_reviews", total: 1, items: [{
      id: "return:7", title: "Сверка FQ · Возвращение №7", assignee: "Руководство", wait_since: 41_400, observed_at: 45_000,
      href, note, next_step: "Откройте заявку и сверьте выданную роль с решением",
    }] }],
  }) : Response.json(testAccount)));
  render(<MemoryRouter><AuthProvider><StaffOverviewPage /></AuthProvider></MemoryRouter>);
  const name = "Проверки выходов 1";
  const queue = within(await screen.findByRole("region", { name }));
  expect(queue.getByRole("heading", { name, level: 3 })).toBeVisible();
  const link = queue.getByRole("link");
  expect(link).toHaveAttribute("href", href);
  expect(within(link).getByText("Сверка FQ · Возвращение №7")).toBeVisible();
  expect(within(link).getByText(`Руководство · ${note}`, { exact: true })).toBeVisible();
  expect(queue.queryByRole("button")).not.toBeInTheDocument();
});

it("links the owner directly to the collector console and explains which operations can continue", async () => {
  const now = Date.UTC(2026, 11, 4, 8, 39) / 1000;
  vi.stubGlobal("fetch", vi.fn(async (path: string) => path === "/api/staff/overview" ? Response.json({
    as_of: now,
    queues: [{ id: "majestic_sources", total: 1, items: [{
      id: "source_access", title: "Majestic запрашивает вход", assignee: "Владелец GOD",
      wait_since: now - 60, observed_at: now - 600, href: "/staff/majestic-recovery",
      note: "Состав свежий. Привязки доступны. Журнал задерживается.",
      next_step: "Откройте консоль Majestic ID и проверьте сеанс.",
    }] }],
  }) : Response.json(testAccount)));
  render(<MemoryRouter><AuthProvider><StaffOverviewPage /></AuthProvider></MemoryRouter>);
  const queue = within(await screen.findByRole("region", { name: "Обновление данных Majestic 1" }));
  const issue = queue.getByRole("link", { name: /Majestic запрашивает вход/ });
  expect(issue).toHaveAttribute("href", "/staff/majestic-recovery");
  expect(issue).toHaveTextContent("Состав свежий. Привязки доступны.");
  expect(issue).toHaveTextContent("Откройте консоль Majestic ID и проверьте сеанс.");
  expect(issue).toHaveTextContent(/11:29 МСК/);
});
