import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { FeaturesContext } from "./features";
import { ApiError, apiRequest, loadCurrentUser, setCsrfToken } from "./api/client";
import { getErrorMessage } from "./lib";
import { LiveUpdatesProvider, liveRefreshIntervalMs, useLiveUpdates } from "./liveUpdates";
import type { MeResponse } from "./types";

type AuthStatus = "loading" | "authenticated" | "anonymous" | "error";
type IdentityRefresh = (reason?: "access" | "economy") => Promise<void>;

interface AuthValue {
  status: AuthStatus;
  me: MeResponse | null;
  error: string | null;
  refresh: () => Promise<void>;
  logout: () => Promise<void>;
}

const AuthContext = createContext<AuthValue | null>(null);
const identityRequestTimeoutMs = 12_000;
const accountReadTimes = new WeakMap<MeResponse, number>();

export function accountReadStartedAt(account: MeResponse): number {
  return accountReadTimes.get(account) ?? -Infinity;
}

function LiveIdentityRefresh({ refresh }: { refresh: IdentityRefresh }) {
  const updates = useLiveUpdates();
  useEffect(() => {
    let accessTimer: number | undefined;
    let economyTimer: number | undefined;
    let lastEconomyRefresh = -Infinity;
    const unsubscribeAccess = updates?.subscribe(["discord_access"], (delay) => {
      window.clearTimeout(accessTimer);
      window.clearTimeout(economyTimer);
      economyTimer = undefined;
      accessTimer = window.setTimeout(() => {
        accessTimer = undefined;
        void refresh();
      }, delay);
    });
    // The access subscription already revalidates the profile during the fallback poll.
    const unsubscribeEconomy = updates?.subscribe(["economy"], (delay) => {
      if (accessTimer !== undefined || economyTimer !== undefined) return;
      economyTimer = window.setTimeout(() => {
        economyTimer = undefined;
        if (document.visibilityState !== "visible") return;
        lastEconomyRefresh = performance.now();
        void refresh("economy");
      }, Math.max(delay, lastEconomyRefresh + liveRefreshIntervalMs - performance.now()));
    }, false);
    return () => {
      unsubscribeAccess?.();
      unsubscribeEconomy?.();
      window.clearTimeout(accessTimer);
      window.clearTimeout(economyTimer);
    };
  }, [updates, refresh]);
  return null;
}

export function AuthProvider({ children }: { children: ReactNode }) {
  const discord = useContext(FeaturesContext)?.discord !== false;
  const [status, setStatus] = useState<AuthStatus>(discord ? "loading" : "anonymous");
  const [me, setMe] = useState<MeResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const pendingRefresh = useRef<AbortController | null>(null);
  const economyRefreshQueued = useRef(false);
  const isLoggingOut = useRef(false);

  const refresh = useCallback<IdentityRefresh>(async function refreshIdentity(reason = "access") {
    if (!discord || isLoggingOut.current) return;
    if (reason === "economy" && pendingRefresh.current) {
      economyRefreshQueued.current = true;
      return;
    }
    pendingRefresh.current?.abort();
    economyRefreshQueued.current = false;
    const controller = new AbortController();
    pendingRefresh.current = controller;
    const startedAt = performance.now();
    let rolesVerified = false;
    let timedOut = false;
    let rejectOnAbort!: () => void;
    const interrupted = new Promise<never>((_, reject) => {
      rejectOnAbort = () => reject(controller.signal.reason);
      controller.signal.addEventListener("abort", rejectOnAbort, { once: true });
    });
    const timeout = window.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, identityRequestTimeoutMs);
    try {
      const result = await Promise.race([interrupted, loadCurrentUser(controller.signal)]);
      if (pendingRefresh.current !== controller || controller.signal.aborted) return;
      rolesVerified = result.permissions?.roles_verified !== false;
      accountReadTimes.set(result, startedAt);
      setMe(result);
      setError(null);
      setStatus("authenticated");
    } catch (requestError) {
      if (pendingRefresh.current !== controller || (controller.signal.aborted && !timedOut)) return;
      setMe(null);
      setCsrfToken(null);
      if (requestError instanceof ApiError && requestError.status === 401) {
        setError(null);
        setStatus("anonymous");
      } else {
        setStatus("error");
        setError(timedOut ? "Проверка доступа заняла слишком много времени. Попробуем снова автоматически." : getErrorMessage(requestError));
      }
    } finally {
      window.clearTimeout(timeout);
      controller.signal.removeEventListener("abort", rejectOnAbort);
      if (pendingRefresh.current === controller) {
        pendingRefresh.current = null;
        const refreshEconomy = economyRefreshQueued.current && rolesVerified && document.visibilityState === "visible";
        economyRefreshQueued.current = false;
        if (refreshEconomy) void refreshIdentity("economy");
      }
    }
  }, [discord]);

  useEffect(() => {
    void refresh();
    return () => pendingRefresh.current?.abort();
  }, [refresh]);

  const needsRoleRetry = status === "error" || me?.permissions?.roles_verified === false;
  useEffect(() => {
    if (!needsRoleRetry) return;
    const retryVisible = () => {
      if (document.visibilityState === "visible" && pendingRefresh.current === null) void refresh();
    };
    const timer = window.setInterval(retryVisible, 15_000 + Math.random() * 5_000);
    document.addEventListener("visibilitychange", retryVisible);
    window.addEventListener("online", retryVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", retryVisible);
      window.removeEventListener("online", retryVisible);
    };
  }, [needsRoleRetry, refresh]);

  const logout = useCallback(async () => {
    isLoggingOut.current = true;
    pendingRefresh.current?.abort();
    try {
      await apiRequest<void>("/api/auth/logout", { method: "POST" });
      setMe(null);
      setCsrfToken(null);
      setStatus("anonymous");
    } finally {
      isLoggingOut.current = false;
    }
  }, []);

  const value = useMemo(
    () => ({ status, me, error, refresh, logout }),
    [status, me, error, refresh, logout],
  );

  const liveSession = status === "authenticated" && me ? `user:${me.user.id}` : status === "anonymous" ? "public" : null;
  return <AuthContext.Provider value={value}>
    <LiveUpdatesProvider sessionKey={liveSession}>
      {status === "authenticated" && <LiveIdentityRefresh refresh={refresh} />}
      {children}
    </LiveUpdatesProvider>
  </AuthContext.Provider>;
}

export function useAuth() {
  const value = useContext(AuthContext);
  if (!value) throw new Error("useAuth must be used inside AuthProvider");
  return value;
}
