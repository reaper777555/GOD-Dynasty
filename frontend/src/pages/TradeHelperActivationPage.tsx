import { Disconnected, useFeatures } from "../features";
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useLocation, useNavigate, useParams } from "react-router-dom";
import { ApiError, apiRequest } from "../api/client";
import { Brand, Button, ErrorState, LoadingState, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate } from "../lib";
import { memberPairingsPath, pairingIdPattern, type TradeHelperPairing } from "./tradehelperPairing";
import "./tradehelper-activation.css";

const fragmentPattern = /^#bind=([A-Za-z0-9_-]{43})$/;
const storedBindingPattern = /^(\d+):([A-Za-z0-9_-]{43})$/;
const bindingLifetimeMs = 10 * 60 * 1000;
const sessionPath = "/api/public/tradehelper/session";

type TradeHelperSession = {
  user: { id: string; display_name: string };
  csrf_token: string;
};

type SessionState = { status: "loading" | "anonymous" | "error" }
  | { status: "authenticated"; session: TradeHelperSession };

function removeBinding(key: string) {
  try { window.sessionStorage.removeItem(key); } catch { /* The browser can disable session storage. */ }
}

function readBinding(key: string) {
  try {
    const match = storedBindingPattern.exec(window.sessionStorage.getItem(key) ?? "");
    if (match && Number(match[1]) > Date.now()) return { token: match[2], saved: true };
    removeBinding(key);
  } catch { /* The original tab can still keep the token in memory. */ }
  return null;
}

function ActivationRequest({ requestId, account, csrfToken, bindToken, clearBindToken }: {
  requestId: string;
  account: string;
  csrfToken: string;
  bindToken: string | null;
  clearBindToken: () => void;
}) {
  const path = `${memberPairingsPath}/${requestId}`;
  const request = useResource<TradeHelperPairing>(path);
  const sending = useRef(false);
  const [pending, setPending] = useState(false);
  const [expired, setExpired] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmation, setConfirmation] = useState<TradeHelperPairing | null>(null);
  const current = request.data?.status === "approved" ? request.data : confirmation ?? request.data;
  const hasConfirmed = current?.status === "approved" || current?.status === "pending_review";

  useEffect(() => {
    if (hasConfirmed && bindToken) clearBindToken();
  }, [bindToken, clearBindToken, hasConfirmed]);

  async function confirm() {
    if (!bindToken || sending.current || expired || current?.status !== "waiting_for_member") return;
    sending.current = true;
    setPending(true);
    setError(null);
    try {
      const result = await apiRequest<TradeHelperPairing>(`${path}/confirm`, {
        method: "POST",
        headers: { "X-CSRF-Token": csrfToken },
        body: JSON.stringify({ bind_token: bindToken }),
      });
      if (result.request_id !== requestId || (result.status !== "pending_review" && result.status !== "approved")) {
        throw new Error("Unexpected confirmation response");
      }
      setConfirmation(result);
      clearBindToken();
    } catch (failure) {
      const status = failure instanceof ApiError ? failure.status : null;
      if (status === 410) {
        clearBindToken();
        setExpired(true);
      } else if (status === 401 || status === 403 || status === 404 || status === 409) {
        setError("Заявка недоступна для текущего аккаунта. Проверьте вход и откройте ссылку из TradeHelper.");
      } else setError("Не удалось подтвердить заявку. Попробуйте ещё раз.");
    } finally {
      sending.current = false;
      setPending(false);
    }
  }

  if (expired) return <Notice tone="error">Срок ссылки истёк. Откройте новую ссылку из TradeHelper.</Notice>;
  if (request.error && !confirmation) return <ErrorState message={request.error} onRetry={() => void request.reload()} />;
  if (!current) return <LoadingState label="Открываем заявку TradeHelper" />;
  if (current.request_id !== requestId) return <Notice tone="error">Не удалось проверить заявку TradeHelper.</Notice>;
  if (current.status === "approved") {
    return <Notice tone="success">Лицензия одобрена. Вернитесь в TradeHelper, чтобы завершить подключение.</Notice>;
  }
  if (current.status === "pending_review") {
    return <>
      <Notice>Заявка передана техподдержке. TradeHelper продолжит подключение после одобрения.</Notice>
      <p>Можно вернуться в TradeHelper. Оставьте приложение открытым.</p>
      {request.error ? <Notice tone="warning">Не удалось обновить статус. Попробуйте ещё раз.</Notice> : null}
      <Button type="button" variant="secondary" disabled={request.loading} onClick={() => void request.reload()}>Проверить статус</Button>
    </>;
  }
  if (current.status !== "waiting_for_member" || !bindToken) {
    return <Notice tone="warning">Откройте ссылку на подключение из TradeHelper.</Notice>;
  }

  return <>
    <p>Сверьте код с тем, что показан в окне TradeHelper.</p>
    <code className="tradehelper-activation__code">{current.user_code}</code>
    <p>Подключаем к аккаунту <strong>{account}</strong>.</p>
    <p>Ссылка действует до <time dateTime={current.expires_at}>{formatDate(current.expires_at, true)}</time>.</p>
    {error ? <Notice tone="error">{error}</Notice> : null}
    <Button type="button" disabled={pending} onClick={() => void confirm()}>
      {pending ? "Подтверждаем…" : "Код совпадает, подключить"}
    </Button>
  </>;
}

function ActivationPage({ requestId }: { requestId: string }) {
  const location = useLocation();
  const navigate = useNavigate();
  const validRequest = pairingIdPattern.test(requestId);
  const bindingKey = `tradehelper.activate.${requestId}`;
  const [binding, setBinding] = useState<{ token: string; saved: boolean } | null>(null);
  const [auth, setAuth] = useState<SessionState>({ status: "loading" });
  const [authAttempt, setAuthAttempt] = useState(0);

  useEffect(() => {
    if (!validRequest) return;
    const controller = new AbortController();
    void (async () => {
      try {
        const session = await apiRequest<TradeHelperSession>(sessionPath, { signal: controller.signal });
        if (controller.signal.aborted) return;
        setAuth(session?.user?.id && session.csrf_token
          ? { status: "authenticated", session } : { status: "error" });
      } catch (failure) {
        if (controller.signal.aborted) return;
        setAuth({ status: failure instanceof ApiError && failure.status === 401 ? "anonymous" : "error" });
      }
    })();
    return () => controller.abort();
  }, [authAttempt, validRequest]);

  function refreshSession() {
    setAuth({ status: "loading" });
    setAuthAttempt(attempt => attempt + 1);
  }

  const clearBindToken = useCallback(() => {
    removeBinding(bindingKey);
    setBinding(null);
  }, [bindingKey]);

  useLayoutEffect(() => {
    if (!location.hash) {
      if (validRequest) setBinding(previous => previous ?? readBinding(bindingKey));
      return;
    }
    const token = validRequest ? fragmentPattern.exec(location.hash)?.[1] : null;
    if (token) {
      let saved = false;
      try {
        window.sessionStorage.setItem(bindingKey, `${Date.now() + bindingLifetimeMs}:${token}`);
        saved = true;
      } catch { /* Keep the fallback sign-in in a separate tab. */ }
      setBinding({ token, saved });
    } else {
      clearBindToken();
    }
    void navigate({ pathname: location.pathname, search: location.search }, { replace: true });
  }, [bindingKey, clearBindToken, location.hash, location.pathname, location.search, navigate, validRequest]);

  const staysInTab = !binding || binding.saved;

  return <main className="auth-gate tradehelper-activation">
    <Brand />
    <h1>Подключение TradeHelper</h1>
    {!validRequest ? <Notice tone="error">Ссылка недействительна. Откройте подключение из TradeHelper.</Notice>
      : auth.status === "loading" ? <LoadingState label="Проверяем сессию" />
        : auth.status === "error" ? <ErrorState message="Не удалось проверить вход через Discord." onRetry={refreshSession} />
          : auth.status === "anonymous" ? <>
            <p>{staysInTab ? "Войдите через Discord. После входа вы вернётесь к подтверждению устройства."
              : "Войдите через Discord в новой вкладке и вернитесь сюда."}</p>
            <div className="tradehelper-activation__actions">
              <a className="button button--primary" href={`/oauth/start?return_to=${encodeURIComponent(location.pathname)}`}
                target={staysInTab ? undefined : "_blank"} rel="noreferrer noopener">Войти через Discord</a>
              {!staysInTab ? <Button type="button" variant="secondary" onClick={refreshSession}>Я вошёл</Button> : null}
            </div>
          </> : auth.status === "authenticated"
            ? <ActivationRequest key={auth.session.user.id} requestId={requestId} account={auth.session.user.display_name}
              csrfToken={auth.session.csrf_token} bindToken={binding?.token ?? null} clearBindToken={clearBindToken} />
            : null}
  </main>;
}

export function TradeHelperActivationPage() {
  return useFeatures().discord ? <ConnectedTradeHelperActivationPage /> : <main id="main-content"><Disconnected service="account" /></main>;
}

function ConnectedTradeHelperActivationPage() {
  const requestId = useParams().requestId?.toLowerCase() ?? "";
  return <ActivationPage key={requestId} requestId={requestId} />;
}
