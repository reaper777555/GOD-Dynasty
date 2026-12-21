import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { expect, it, vi } from "vitest";

const testId = "049d760e-0000-4000-8000-000000000001";

it.each([true, false])("reports displayed=%s only after the Push Worker calls the browser", async shown => {
  const handlers = {};
  let settle;
  const display = new Promise((resolve, reject) => {
    settle = shown ? resolve : () => reject(new Error("notifications disabled"));
  });
  const notify = vi.fn(() => display);
  const send = vi.fn();
  runInNewContext(readFileSync("public/god-push-worker.js", "utf8"), {
    URL, self: {
      location: { origin: "https://god.test" }, addEventListener: (name, callback) => {
        handlers[name] = callback;
      },
      registration: { showNotification: notify }, clients: { matchAll: async () => [{ postMessage: send }] },
    },
  });
  const waitUntil = vi.fn();
  handlers.push({ data: { json: () => ({ title: "Проверка", url: "/dashboard/notifications", test_id: testId }) }, waitUntil });
  expect(notify).toHaveBeenCalledExactlyOnceWith("Проверка", expect.objectContaining({
    data: { url: "https://god.test/dashboard/notifications" },
  }));
  expect(send).not.toHaveBeenCalled();
  settle();
  await waitUntil.mock.calls[0][0];
  expect(send).toHaveBeenCalledExactlyOnceWith({ type: "god-push-test", testId, shown });
});
