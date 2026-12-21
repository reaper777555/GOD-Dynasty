import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { testAccount } from "../testAccount";
import { useAuth } from "../auth";
import { MemberLayout, StaffLayout, visibleStaffNavigation } from "./AppLayout";

vi.mock("../auth", () => ({ useAuth: vi.fn() }));
afterEach(cleanup);

function showLayout(staff = false) {
  vi.mocked(useAuth).mockReturnValue({
    me: testAccount, status: "authenticated", error: null, refresh: vi.fn(), logout: vi.fn(),
  });
  render(<MemoryRouter initialEntries={[staff ? "/staff/settings" : "/dashboard/notifications"]}>
    <header className="gn-mast"><button>Все разделы</button></header>
    {staff ? <StaffLayout /> : <MemberLayout />}
  </MemoryRouter>);
}

describe("cabinet navigation", () => {
  it("keeps the active sections and available destinations in both workspaces", () => {
    showLayout();
    const help = within(screen.getByRole("group", { name: "Помощь" }));
    expect(help.getAllByRole("link").map(a => a.getAttribute("href"))).toEqual([
      "/dashboard/support", "/dashboard/notifications",
    ]);
    expect(help.getByText("Уведомления").closest("a")).toHaveAttribute("aria-current", "page");
    const system = visibleStaffNavigation(true, true, true, true).filter(item => item.section === "Система");
    expect(system.map(item => item.to)).toEqual([
      "/staff/audit", "/staff/tasks", "/staff/reports", "/staff/notifications", "/staff/settings",
    ]);
  });

  it.each([false, true])("isolates the drawer and restores focus on Escape for staff=%s", async staff => {
    showLayout(staff);
    const trigger = screen.getByRole("button", { name: "Открыть меню" });
    const mast = screen.getByRole("button", { name: "Все разделы" }).closest("header");
    fireEvent.click(trigger);
    const drawer = screen.getByRole("dialog");
    const close = within(drawer).getByRole("button", { name: "Закрыть меню" });
    const logout = within(drawer).getByRole("button", { name: "Выйти" });
    expect(close).toHaveFocus();
    expect(mast).toHaveAttribute("inert");
    fireEvent.keyDown(close, { key: "Tab", shiftKey: true });
    expect(logout).toHaveFocus();
    fireEvent.keyDown(logout, { key: "Tab" });
    expect(close).toHaveFocus();
    fireEvent.keyDown(drawer, { key: "Escape" });
    expect(mast).not.toHaveAttribute("inert");
    await waitFor(() => expect(trigger).toHaveFocus());
  });
});

describe("staff economy navigation", () => {
  it("hides every economy control from recruiter and senior sessions", () => {
    const paths = visibleStaffNavigation(false).map((item) => item.to);

    expect(paths).toContain("/staff/applications");
    expect(paths).toContain("/staff/news");
    expect(paths).not.toContain("/staff/orders");
    expect(paths).not.toContain("/staff/shop");
    expect(paths).not.toContain("/staff/raffle");
    expect(paths).not.toContain("/staff/activity");
    expect(paths).not.toContain("/staff/adjustments");
  });

  it("shows the full economy control set to an economy administrator", () => {
    const items = visibleStaffNavigation(true);
    const paths = items.map((item) => item.to);

    expect(paths).toEqual(expect.arrayContaining([
      "/staff/orders",
      "/staff/shop",
      "/staff/raffle",
      "/staff/activity",
      "/staff/adjustments",
    ]));
    expect(items.find((item) => item.to === "/staff/shop")?.label).toBe("Бонусы и бусты");
  });

  it("shows the knowledge editor only to leadership and super-admins", () => {
    expect(visibleStaffNavigation(true).map((item) => item.to)).not.toContain("/staff/knowledge");
    expect(visibleStaffNavigation(false, false, true).map((item) => item.to)).toContain("/staff/knowledge");
    expect(visibleStaffNavigation(false, true).map((item) => item.to)).toContain("/staff/knowledge");
  });

  it("shows shared tasks only when the server grants task board access", () => {
    expect(visibleStaffNavigation(true, false, true).map((item) => item.to)).not.toContain("/staff/tasks");
    expect(visibleStaffNavigation(false, false, false, true).map((item) => item.to)).toContain("/staff/tasks");
  });
});
