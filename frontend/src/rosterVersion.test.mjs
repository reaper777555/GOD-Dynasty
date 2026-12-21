// @vitest-environment node
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { JSDOM } from "jsdom";
import { describe, expect, it, vi } from "vitest";

const source = readFileSync(new URL("../public/god-roster-version.js", import.meta.url), "utf8");
const current = "/assets/index-current.js";
const currentStyles = ["/assets/index-current.css", "/assets/roster-current.css"];
const origin = "https://god.example";

function shell(entry, styles = currentStyles) {
  return `<!doctype html><head><script type="module" src="${entry}"></script>
    ${styles.map(style => `<link rel="stylesheet" href="${style}">`).join("")}</head>
    <div id="root"><input type="search"></div>`;
}

function response(document) {
  return {
    ok: true,
    headers: new Headers({ "content-type": "text/html" }),
    text: async () => document,
  };
}

function useFixture({
  path = "/roster", html = shell(current), outcome = response(shell("/assets/index-next.js")), storage = new Map(),
} = {}) {
  const { window: dom } = new JSDOM(html, { url: origin, pretendToBeVisual: true });
  const location = { origin, pathname: path, reload: vi.fn() };
  const navigator = { onLine: true };
  const callbacks = new Map();
  const fetch = vi.fn().mockResolvedValue(outcome);
  let now = 1000;
  let mutate;
  let tick;
  const setInterval = vi.fn(callback => {
    tick = callback;
    return 1;
  });
  const clearInterval = vi.fn(() => { tick = undefined });
  const fakeWindow = {
    location, setInterval, clearInterval, setTimeout: vi.fn(), clearTimeout: vi.fn(),
    addEventListener: (event, callback) => callbacks.set(event, callback),
  };
  runInNewContext(source, {
    window: fakeWindow, document: dom.document, URL, DOMParser: dom.DOMParser, navigator, fetch,
    AbortController, Date: { now: () => now },
    MutationObserver: class {
      constructor(callback) { mutate = callback }
      observe() {}
    },
    sessionStorage: { getItem: key => storage.get(key), setItem: (key, value) => storage.set(key, value) },
  });
  return {
    ...fakeWindow, document: dom.document, navigator, fetch, mutate: () => mutate(),
    advance: () => { now += 60_000; tick?.() },
    event: name => callbacks.get(name)?.(),
  };
}

const settled = () => new Promise(resolve => setImmediate(resolve));

describe("roster version check", () => {
  it("reloads once per target version even if an old page is served again", async () => {
    const storage = new Map();
    const first = useFixture({ storage });
    await settled();
    expect(first.fetch).toHaveBeenCalledWith("/roster", expect.objectContaining({ cache: "no-store", redirect: "error" }));
    expect(first.location.reload).toHaveBeenCalledOnce();

    const staleAgain = useFixture({ storage });
    await settled();
    expect(staleAgain.location.reload).not.toHaveBeenCalled();
  });

  it("detects stylesheet-only updates and respects stylesheet order", async () => {
    const fixture = useFixture({ path: "/staff/roster", outcome: response(shell(current, [...currentStyles].reverse())) });
    await settled();
    expect(fixture.fetch.mock.calls[0][0]).toBe("/staff/roster");
    expect(fixture.location.reload).toHaveBeenCalledOnce();
  });

  it("preserves the current bundle when only a lazy stylesheet was appended", async () => {
    const fixture = useFixture({ outcome: response(shell(current)) });
    await settled();
    const link = fixture.document.createElement("link");
    link.rel = "stylesheet";
    link.href = "/assets/lazy-roster.css";
    fixture.document.head.append(link);
    fixture.advance();
    await settled();
    expect(fixture.fetch).toHaveBeenCalledTimes(2);
    expect(fixture.location.reload).not.toHaveBeenCalled();
  });

  it("starts on SPA navigation to the roster and aborts checks when leaving it", async () => {
    const fixture = useFixture({ path: "/dashboard" });
    expect(fixture.fetch).not.toHaveBeenCalled();
    expect(fixture.setInterval).not.toHaveBeenCalled();
    fixture.location.pathname = "/roster";
    fixture.mutate();
    expect(fixture.fetch).toHaveBeenCalledOnce();
    fixture.location.pathname = "/dashboard";
    fixture.mutate();
    await settled();
    expect(fixture.fetch.mock.calls[0][1].signal.aborted).toBe(true);
    expect(fixture.location.reload).not.toHaveBeenCalled();

    fixture.advance();
    expect(fixture.fetch).toHaveBeenCalledOnce();
  });

  it("defers renewals during search and stops checking when offline", async () => {
    const fixture = useFixture();
    const search = fixture.document.querySelector("input");
    search.focus();
    await settled();
    expect(fixture.location.reload).not.toHaveBeenCalled();
    fixture.advance();
    expect(fixture.fetch).toHaveBeenCalledOnce();

    search.blur();
    fixture.navigator.onLine = false;
    fixture.event("offline");
    fixture.advance();
    expect(fixture.fetch).toHaveBeenCalledOnce();

    fixture.navigator.onLine = true;
    fixture.event("online");
    await settled();
    expect(fixture.location.reload).toHaveBeenCalledOnce();
  });
});
