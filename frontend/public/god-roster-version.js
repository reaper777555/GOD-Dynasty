(() => {
  const root = document.getElementById("root");
  if (!root) return;

  const origin = window.location.origin;
  const intervalMs = 60_000;
  const checkTimeoutMs = 4_000;
  const minCheckGapMs = 10_000;
  const historyKey = "god-roster-applied-updates";
  const maxHtmlLength = 65_536;
  let timer;
  let inFlight;
  let lastCheckedAt = -Infinity;

  function localReference(reference) {
    if (!reference) return null;
    try {
      const url = new URL(reference, origin);
      return url.origin === origin ? url.pathname + url.search : null;
    } catch {
      return null;
    }
  }

  function signature(page) {
    const entry = localReference(page.querySelector('script[type="module"][src]')?.getAttribute("src"));
    if (!entry || !/^\/assets\/index-[\w-]+\.js(?:\?|$)/.test(entry)) return null;
    const styles = [...page.head.querySelectorAll('link[rel~="stylesheet"][href]')]
      .map(link => localReference(link.getAttribute("href")))
      .filter(Boolean);
    return JSON.stringify([entry, ...styles]);
  }

  // The defer script precedes the entry so lazily added styles cannot change the starting signature.
  const loaded = signature(document);
  if (!loaded) return;

  function isVisibleRoster() {
    return /^\/(?:staff\/)?roster\/?$/.test(window.location.pathname)
      && document.visibilityState === "visible" && navigator.onLine;
  }

  function busy() {
    const editing = document.activeElement?.closest('form, input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="textbox"]');
    if (editing) return true;
    return [...document.querySelectorAll('dialog[open], [role="dialog"], [aria-modal="true"]')]
      .some(dialog => dialog.getClientRects().length > 0);
  }

  function markAttempt(next) {
    try {
      const previous = JSON.parse(sessionStorage.getItem(historyKey) ?? "[]");
      if (!Array.isArray(previous) || previous.includes(next)) return false;
      sessionStorage.setItem(historyKey, JSON.stringify([...previous.slice(-15), next]));
      return true;
    } catch {
      // Without durable per-tab state a controlled reload could become a loop.
      return false;
    }
  }

  async function check() {
    if (!isVisibleRoster() || inFlight || busy() || Date.now() - lastCheckedAt < minCheckGapMs) return;
    const path = window.location.pathname;
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), checkTimeoutMs);
    inFlight = controller;
    lastCheckedAt = Date.now();
    try {
      const response = await fetch(path, {
        cache: "no-store",
        redirect: "error",
        headers: { Accept: "text/html" },
        signal: controller.signal,
      });
      if (!response.ok || !response.headers.get("content-type")?.includes("text/html")) return;
      const html = await response.text();
      if (html.length > maxHtmlLength || controller.signal.aborted) return;
      const next = signature(new DOMParser().parseFromString(html, "text/html"));
      if (next && next !== loaded && isVisibleRoster() && window.location.pathname === path && !busy() && markAttempt(next)) {
        window.location.reload();
      }
    } catch {
      // Keep the open roster usable when the verification request cannot complete.
    } finally {
      window.clearTimeout(timeout);
      inFlight = undefined;
    }
  }

  function sync(checkNow = false) {
    if (!isVisibleRoster()) {
      window.clearInterval(timer);
      timer = undefined;
      inFlight?.abort();
      return;
    }
    if (timer === undefined) {
      timer = window.setInterval(check, intervalMs);
      checkNow = true;
    }
    if (checkNow) void check();
  }

  // React Router can change the URL without firing popstate.
  new MutationObserver(() => sync()).observe(root, { childList: true, subtree: true });
  document.addEventListener("visibilitychange", () => sync(true));
  window.addEventListener("pageshow", () => sync(true));
  window.addEventListener("popstate", () => sync(true));
  window.addEventListener("online", () => sync(true));
  window.addEventListener("offline", () => sync());
  sync();
})();
