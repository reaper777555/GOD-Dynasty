// @vitest-environment node
import { readFileSync } from "node:fs";
import { JSDOM } from "jsdom";
import { afterEach, expect, it, vi } from "vitest";

let page;
afterEach(() => page?.close());

function openPage(path, markup = "", account = null) {
  page = new JSDOM(`<div id="root">${markup}</div>`, {
    url: "https://god.test" + path, runScripts: "outside-only",
  }).window;
  page.document.documentElement.dataset.services = "discord servers market";
  page.requestAnimationFrame = callback => queueMicrotask(() => { if (!page.closed) callback(); });
  page.fetch = vi.fn(async url => {
    if (url !== "/api/me") throw new Error("Unexpected request");
    return { ok: !!account, json: async () => account };
  });
  page.HTMLDialogElement.prototype.showModal = function () { this.open = true; };
  page.HTMLDialogElement.prototype.close = function () {
    this.open = false;
    this.dispatchEvent(new page.Event("close"));
  };
  return page.document;
}

it("renders public destinations before the identity request finishes and marks each current route once", () => {
  const doc = openPage("/news/42");
  page.fetch = vi.fn(() => new Promise(() => {}));
  page.eval(readFileSync("public/assets/god-account.js", "utf8"));
  const toggle = doc.querySelector(".gn-toggle");
  const active = () => [...doc.querySelectorAll(".gn-pages [aria-current=page]")].map(a => a.textContent);
  expect(active()).toEqual(["Новости"]);
  for (const [path, title] of [
    ["/guides", "Гайды"], ["/animations.html", "Анимации"], ["/capture-map.html", "Карта"],
    ["/#game-servers", "Серверы"], ["/#main-content", "Главная"],
  ]) {
    page.history.replaceState(null, "", path);
    page.dispatchEvent(new page.Event("hashchange"));
    expect(active()).toEqual([title]);
  }
  toggle.click();
  expect(toggle).toHaveAttribute("aria-expanded", "true");
  doc.querySelector(".gn-dialog-head button").click();
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  expect(page.fetch).toHaveBeenCalledTimes(1);
});

it("allows the server picker to close when the profile opens and restores keyboard focus", async () => {
  const doc = openPage("/marketplace", "", {
    ok: true, user: { display_name: "Игрок" }, permissions: { member: true },
  });
  const outsideClick = vi.fn();
  doc.addEventListener("click", outsideClick);
  page.eval(readFileSync("public/assets/god-account.js", "utf8"));
  await vi.waitFor(() => expect(doc.querySelector(".ghud-profile-trigger")).not.toBeNull());
  const trigger = doc.querySelector(".ghud-profile-trigger");
  trigger.click();
  expect(outsideClick).toHaveBeenCalledOnce();
  expect(trigger).toHaveAttribute("aria-expanded", "true");
  doc.querySelector(".ghud-drop-item").focus();
  doc.dispatchEvent(new page.KeyboardEvent("keydown", { key: "Escape" }));
  expect(trigger).toHaveAttribute("aria-expanded", "false");
  expect(doc.activeElement).toBe(trigger);
});

it("reopens the selected staff group and limits search to the links supplied by React", async () => {
  const doc = openPage("/staff/settings", `
    <div class="app-shell app-shell--staff"><aside class="sidebar">
      <nav class="app-nav">
        <div class="staff-nav-group"><div class="staff-nav-group__title">Состав</div>
          <a href="/staff/roster">Состав семьи</a></div>
        <div class="staff-nav-group"><div class="staff-nav-group__title">Система</div>
          <a href="/staff/settings" aria-current="page">Настройки</a></div>
      </nav>
    </aside><header class="mobile-app-header"></header><main id="app-content"></main></div>
  `);
  page.eval(readFileSync("public/assets/god-cabinet.js", "utf8"));
  const groups = doc.querySelectorAll(".gc-group");
  groups[0].click();
  expect(groups[1]).toHaveAttribute("aria-expanded", "false");
  doc.querySelector(".sidebar").classList.add("is-open");
  await Promise.resolve();
  expect(groups[1]).toHaveAttribute("aria-expanded", "true");
  expect(doc.querySelector(".mobile-app-header")).toHaveAttribute("data-gc-section", "Настройки");
  doc.querySelector(".gc-find").click();
  expect([...doc.querySelectorAll(".gc-go")].map(a => a.textContent)).toEqual(["Состав семьи", "Настройки"]);
  expect(doc.querySelector(".gc-go[aria-current=page]")).toHaveTextContent("Настройки");
  expect(page.fetch).not.toHaveBeenCalled();
});

it("keeps a single native sort selector on the standalone React marketplace", async () => {
  const doc = openPage("/marketplace", '<main class="market-shell"><select><option>Цена</option></select></main>');
  page.eval(readFileSync("public/assets/god-account.js", "utf8"));
  await Promise.resolve();
  expect(doc.querySelectorAll("select")).toHaveLength(1);
  expect(doc.querySelector("select")).not.toHaveClass("gsel-native-hidden");
  expect(doc.querySelector(".gsel-wrap")).toBeNull();
});

it("never advertises sign-in or a broken server anchor while integrations are disabled", () => {
  const doc = openPage("/");
  doc.documentElement.dataset.services = "";
  page.eval(readFileSync("public/assets/god-account.js", "utf8"));
  expect(doc.querySelector('a[href^="/oauth/"],a[href="/#game-servers"]')).toBeNull();
  expect(doc.querySelector('.gn-pages a[href="/guides"]')).not.toBeNull();
  expect(doc.querySelector('.gn-pages a[href="/join"]')).toHaveTextContent("Вступить");
  expect(page.fetch).not.toHaveBeenCalled();
  doc.documentElement.dataset.services = "discord servers";
  doc.dispatchEvent(new page.Event("god:services"));
  expect(doc.querySelector('a[href^="/oauth/"]')).not.toBeNull();
  expect(doc.querySelector('a[href="/#game-servers"]')).not.toBeNull();
  expect(page.fetch).toHaveBeenCalledOnce();
});
