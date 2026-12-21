import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setCsrfToken } from "../api/client";
import { BrowserNotificationSettings } from "./BrowserNotificationsPage";

const root = "/api/me/notifications";
const providerSubscription = { endpoint: "https://push.example.invalid/fcm/send/browser-fixture", keys: {} };

describe("current browser notification check", () => {
  const saved = Object.getOwnPropertyDescriptor(navigator, "serviceWorker");

  afterEach(() => {
    cleanup();
    setCsrfToken(null);
    if (saved) Object.defineProperty(navigator, "serviceWorker", saved);
    else Reflect.deleteProperty(navigator, "serviceWorker");
    vi.unstubAllGlobals();
  });

  function setup() {
    setCsrfToken("fixture-csrf");
    vi.stubGlobal("PushManager", class {});
    vi.stubGlobal("Notification", { permission: "granted" });
    const scriptURL = new URL("/god-push-worker.js", window.location.origin).href;
    const worker = new EventTarget();
    const getRegistration = vi.fn(async () => ({
      active: { scriptURL }, pushManager: { getSubscription: async () => ({ toJSON: () => providerSubscription }) },
    }));
    Object.defineProperty(navigator, "serviceWorker", { configurable: true, value: Object.assign(worker, { getRegistration }) });
    const received = vi.fn();
    const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
      if (path === root) return Response.json({
        available: true, enabled: true, public_key: "fixture-public-key", categories: [], allowed_categories: [], devices: [],
      });
      if (path === `${root}/devices/test`) {
        expect(new Headers(init?.headers).get("X-CSRF-Token")).toBe("fixture-csrf");
        received(JSON.parse(String(init?.body)));
        return Response.json({ ok: true, provider_accepted: true }, { status: 202 });
      }
      throw new Error(`Unexpected request ${path}`);
    });
    vi.stubGlobal("fetch", fetchMock);
    render(<BrowserNotificationSettings />);
    return { worker, scriptURL, received };
  }

  it.each([true, false])("waits for the matching service worker to confirm display=%s", async shown => {
    const { worker, scriptURL, received } = setup();
    const button = await screen.findByRole("button", { name: "Проверить уведомления на этом устройстве" });
    fireEvent.click(button);
    await waitFor(() => expect(received).toHaveBeenCalledOnce());
    const request = received.mock.calls[0][0];
    expect(request.subscription).toEqual(providerSubscription);
    const report = (ackId: string, activeScript: string) => worker.dispatchEvent(Object.assign(new Event("message"), {
      source: { scriptURL: activeScript }, data: { type: "god-push-test", shown, testId: ackId },
    }));
    act(() => { report("unrelated", scriptURL); report(request.test_id, `${scriptURL}.other`); });
    expect(button).toBeDisabled();
    expect(screen.queryByText("Браузер подтвердил показ тестового уведомления.")).toBeNull();
    act(() => { report(request.test_id, scriptURL); });
    const feedback = shown ? "Браузер подтвердил показ тестового уведомления."
      : "Браузер получил тест и не смог показать его. Проверьте разрешения уведомлений.";
    expect(await screen.findByText(feedback)).toBeVisible();
    expect(button).toBeEnabled();
  });
});
