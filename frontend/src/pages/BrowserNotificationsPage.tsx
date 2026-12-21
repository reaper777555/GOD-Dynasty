import { useId, useRef, useState } from "react";
import { ApiError, apiRequest } from "../api/client";
import { Button, ErrorState, LoadingState, Notice, PageTitle } from "../components/ui";
import { useResource } from "../hooks";
import "./browser-notifications.css";

type EventCategory = "support_new" | "support_reply" | "feedback_new" | "feedback_reply" | "feedback_decision"
  | "application_status" | "application_new";
type PushState = {
  available: boolean;
  enabled: boolean;
  public_key: string | null;
  categories: EventCategory[];
  allowed_categories: EventCategory[];
  devices: { id: string; created_at: number }[];
};

const endpoint = "/api/me/notifications";
const noCache = { cache: "no-store" } as const;
const workerPath = "/god-push-worker.js";
const labels: Record<EventCategory, string> = {
  support_new: "Новое обращение в поддержку",
  support_reply: "Мои обращения · отправка и ответы",
  feedback_new: "Новое предложение",
  feedback_reply: "Мои предложения · отправка и ответы",
  feedback_decision: "Решение по предложению",
  application_status: "Статус моей заявки",
  application_new: "Новые заявки на вступление",
};

function supportsPush() {
  return "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;
}

function keyBytes(key: string) {
  const padded = (key + "=".repeat((4 - key.length % 4) % 4)).replaceAll("-", "+").replaceAll("_", "/");
  return Uint8Array.from(atob(padded), (char) => char.charCodeAt(0));
}

type TestResult = "shown" | "not-shown" | "timeout";

function waitForTestNotification(scriptURL: string, testId: string) {
  let stop = () => {};
  const result = new Promise<TestResult>(resolve => {
    function finish(outcome: TestResult) {
      window.clearTimeout(timer);
      navigator.serviceWorker.removeEventListener("message", onMessage);
      resolve(outcome);
    }
    function onMessage(event: MessageEvent) {
      if (!event.source || !("scriptURL" in event.source) || event.source.scriptURL !== scriptURL) return;
      const message = event.data;
      if (message?.type === "god-push-test" && message.testId === testId && typeof message.shown === "boolean") {
        finish(message.shown ? "shown" : "not-shown");
      }
    }
    const timer = window.setTimeout(() => finish("timeout"), 20_000);
    stop = () => finish("timeout");
    navigator.serviceWorker.addEventListener("message", onMessage);
  });
  return { result, stop };
}

export function BrowserNotificationsPage() {
  return <><PageTitle title="Уведомления" /><BrowserNotificationSettings /></>;
}

export function BrowserNotificationSettings({ applicationOnly = false }: { applicationOnly?: boolean }) {
  const scope = applicationOnly ? "?scope=application" : "";
  const settingsEndpoint = `${endpoint}${scope}`;
  const devicesEndpoint = `${endpoint}/devices${scope}`;
  const current = useResource<PushState>(settingsEndpoint, noCache);
  const headingId = useId();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const expiredEndpoint = useRef<string | null>(null);
  const state = current.data;

  async function perform(action: () => Promise<void>, success?: string, reload = true) {
    if (busy) return;
    setBusy(true);
    setMessage("");
    setError("");
    try {
      await action();
      if (reload) await current.reload();
      if (success) setMessage(success);
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Не удалось изменить уведомления.");
    } finally {
      setBusy(false);
    }
  }

  async function save(enabled: boolean, categories: EventCategory[]) {
    await apiRequest(settingsEndpoint, { ...noCache, method: "PUT", body: JSON.stringify({ enabled, categories }) });
  }

  async function connectDevice() {
    if (!state?.public_key || !supportsPush()) return;
    const publicKey = state.public_key;
    await perform(async () => {
      const permission = Notification.permission === "granted" ? "granted" : await Notification.requestPermission();
      if (permission !== "granted") {
        throw new Error(permission === "denied"
          ? "Браузер заблокировал уведомления. Разрешите их для GOD в настройках сайта."
          : "Подтвердите разрешение на уведомления в браузере.");
      }
      await navigator.serviceWorker.register(workerPath, { scope: "/" });
      const registration = await navigator.serviceWorker.ready;
      const applicationServerKey = keyBytes(publicKey);
      let subscription = await registration.pushManager.getSubscription();
      const oldKey = subscription?.options.applicationServerKey;
      const expired = subscription?.endpoint === expiredEndpoint.current;
      if (subscription && (expired || (oldKey && !new Uint8Array(oldKey).every((byte, index) => byte === applicationServerKey[index])))) {
        await subscription.unsubscribe();
        if (expired) expiredEndpoint.current = null;
        subscription = null;
      }
      const created = !subscription;
      subscription ??= await registration.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey });
      try {
        await apiRequest(devicesEndpoint, {
          ...noCache, method: "POST",
          body: JSON.stringify({ subscription: subscription.toJSON(),
            categories: applicationOnly ? ["application_status"] : state.categories }),
        });
      } catch (failure) {
        if (created) await subscription.unsubscribe().catch(() => undefined);
        throw failure;
      }
    }, applicationOnly ? "Уведомления о заявке подключены в этом браузере." : "Уведомления подключены в этом браузере.");
  }

  async function testCurrentDevice() {
    if (!supportsPush()) return;
    await perform(async () => {
      if (Notification.permission !== "granted") {
        throw new Error("Разрешите уведомления для GOD в настройках браузера.");
      }
      const registration = await navigator.serviceWorker.getRegistration("/");
      const scriptURL = new URL(workerPath, window.location.origin).href;
      const subscription = registration?.active?.scriptURL === scriptURL && await registration.pushManager.getSubscription();
      if (!subscription) throw new Error("Сначала подключите этот браузер.");

      const testId = crypto.randomUUID();
      const receipt = waitForTestNotification(scriptURL, testId);
      try {
        const response = await apiRequest<{ provider_accepted: boolean }>(`${endpoint}/devices/test${scope}`, {
          ...noCache, method: "POST", signal: AbortSignal.timeout(12_000),
          body: JSON.stringify({ subscription: subscription.toJSON(), test_id: testId }),
        });
        if (response?.provider_accepted !== true) throw new Error("Сервис доставки не подтвердил приём теста.");
        const outcome = await receipt.result;
        if (outcome === "shown") setMessage("Браузер подтвердил показ тестового уведомления.");
        else if (outcome === "not-shown") throw new Error("Браузер получил тест и не смог показать его. Проверьте разрешения уведомлений.");
        else throw new Error("Сервис принял тест, но показ в браузере пока не подтверждён.");
      } catch (failure) {
        if (failure instanceof ApiError && failure.payload?.code === "push_test_device_expired") {
          expiredEndpoint.current = subscription.endpoint;
        }
        throw failure;
      } finally {
        receipt.stop();
      }
    }, undefined, false);
  }

  async function disable() {
    if (!state) return;
    await perform(async () => {
      await save(false, state.categories);
      if (!applicationOnly && supportsPush()) {
        const registration = await navigator.serviceWorker.getRegistration("/");
        const subscription = await registration?.pushManager.getSubscription();
        await subscription?.unsubscribe().catch(() => undefined);
      }
    }, applicationOnly ? "Уведомления о заявке отключены." : "Уведомления отключены на всех устройствах.");
  }

  return <>
    {current.loading && !state ? <LoadingState label="Загружаем настройки уведомлений" /> : null}
    {current.error ? <ErrorState message={current.error} onRetry={() => void current.reload()} /> : null}
    {error ? <Notice tone="error">{error}</Notice> : null}
    {message ? <Notice tone="success">{message}</Notice> : null}
    {state ? <section className={applicationOnly ? "browser-notifications" : "panel browser-notifications"} aria-labelledby={headingId}>
      <div className="browser-notifications__main">
        <div>
          <h2 id={headingId}>{applicationOnly ? "Уведомления о заявке" : "Уведомления на устройстве"}</h2>
          <p>{applicationOnly
            ? "Браузер сообщит, когда заявку получат, попросят уточнение, назначат обзвон или примут решение."
            : "Выберите события, о которых хотите узнать. При первом подключении браузер попросит разрешение."}</p>
        </div>
        <button type="button" className="browser-notifications__switch" role="switch"
          aria-checked={state.enabled} aria-labelledby={headingId}
          disabled={busy || !state.available || (!supportsPush() && !state.enabled)}
          onClick={() => void (state.enabled ? disable() : connectDevice())} />
      </div>
      {!state.available ? <Notice>Сервис уведомлений сейчас недоступен.</Notice> : null}
      {state.available && !supportsPush() ? <Notice>В этом браузере нет поддержки системных уведомлений.</Notice> : null}
      {state.enabled ? <div className="browser-notifications__actions">
        <Button type="button" variant="secondary" disabled={busy || !supportsPush()}
          onClick={() => void connectDevice()}>Подключить этот браузер</Button>
        {!applicationOnly ? <Button type="button" variant="secondary"
          disabled={busy || !state.available || !supportsPush()} onClick={() => void testCurrentDevice()}>
          Проверить уведомления на этом устройстве
        </Button> : null}
      </div> : null}
      {!applicationOnly ? <fieldset disabled={busy || !state.available}>
        <legend>Что получать</legend>
        {state.allowed_categories.map(category => <label key={category} className="browser-notifications__choice">
          <input type="checkbox" checked={state.categories.includes(category)}
            onChange={(event) => {
              const categories = event.currentTarget.checked ? [...state.categories, category] :
                state.categories.filter(selected => selected !== category);
              void perform(() => save(state.enabled, categories));
            }} />
          {labels[category]}
        </label>)}
      </fieldset> : null}
      {!applicationOnly && state.devices.length ? <details>
        <summary>Подключённые браузеры ({state.devices.length})</summary>
        <ul className="browser-notifications__devices">
          {state.devices.map((device, index) => <li key={device.id}>
            <span>Браузер {index + 1}</span>
            <Button type="button" variant="secondary" disabled={busy}
              onClick={() => void perform(async () => {
                await apiRequest(`${endpoint}/devices/${encodeURIComponent(device.id)}`, { ...noCache, method: "DELETE" });
              })}>Отключить</Button>
          </li>)}
        </ul>
      </details> : null}
    </section> : null}
  </>;
}
