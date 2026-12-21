import { createContext, useContext, useEffect, useMemo, type ReactNode } from "react";

const topics = ["applications", "activity", "economy", "news", "news_public", "leaderboard", "roster", "audit", "settings", "majestic", "majestic_auctions", "majestic_presence", "majestic_ranks", "capture_replays", "discord_access", "task_board"] as const;
export type LiveTopic = (typeof topics)[number];
const allowedTopics = new Set<string>(topics);
const noTopics: ReadonlySet<LiveTopic> = new Set();
const accessTopic: ReadonlySet<LiveTopic> = new Set(["discord_access"]);
const initialReconnectMs = 30_000;
const connectedReconnectMs = 3_000;
const maxReconnectMs = 120_000;
const reconnectJitterMs = 6_000;
const broadcastJitterMs = 1_000;
const fallbackMs = 60_000;
export const liveRefreshIntervalMs = 5_000;

interface Listener {
  topics: readonly LiveTopic[];
  refresh: (extraDelayMs: number) => void;
  fallback: boolean;
  confirmationChanged?: () => void;
}

interface LiveUpdates {
  listeners: Set<Listener>;
  hasConfirmedTopics: (topics: readonly LiveTopic[]) => boolean;
  setConfirmedTopics: (topics: ReadonlySet<LiveTopic>) => void;
  subscribe: (
    topics: readonly LiveTopic[], refresh: Listener["refresh"], fallback?: boolean, confirmationChanged?: () => void,
  ) => () => void;
}

const LiveUpdatesContext = createContext<LiveUpdates | null>(null);
export const useLiveUpdates = () => useContext(LiveUpdatesContext);

function readTopics(event: MessageEvent<string>): ReadonlySet<LiveTopic> {
  if (typeof event.data !== "string" || event.data.length > 2048) return noTopics;
  try {
    const payload: unknown = JSON.parse(event.data);
    if (!payload || typeof payload !== "object" || !("topics" in payload) || !Array.isArray(payload.topics)) return noTopics;
    return new Set(payload.topics.filter((topic): topic is LiveTopic => typeof topic === "string" && allowedTopics.has(topic)));
  } catch {
    return noTopics;
  }
}

export function LiveUpdatesProvider({ sessionKey, children }: { sessionKey: string | null; children: ReactNode }) {
  const updates = useMemo<LiveUpdates>(() => {
    const listeners = new Set<Listener>();
    let confirmedTopics = noTopics;
    const hasConfirmedTopics = (topics: readonly LiveTopic[]) => topics.every(topic => confirmedTopics.has(topic));
    return {
      listeners,
      hasConfirmedTopics,
      setConfirmedTopics(next) {
        const previous = confirmedTopics;
        confirmedTopics = next;
        for (const listener of listeners) {
          if (listener.confirmationChanged && listener.topics.every(topic => previous.has(topic)) !== hasConfirmedTopics(listener.topics)) {
            listener.confirmationChanged();
          }
        }
      },
      subscribe(topics, refresh, fallback = true, confirmationChanged) {
        const listener = { topics, refresh, fallback, confirmationChanged };
        listeners.add(listener);
        return () => { listeners.delete(listener); };
      },
    };
  }, []);

  useEffect(() => {
    if (!sessionKey) return;
    const authenticated = sessionKey.startsWith("user:");
    const broadcastDelay = Math.floor(Math.random() * (broadcastJitterMs + 1));
    let stream: EventSource | null = null;
    let connected = false;
    let gap = false;
    let retryDelay = initialReconnectMs;
    let reconnect: number | undefined;
    let fallback: number | undefined;
    const visible = () => document.visibilityState === "visible";

    function notify(changed?: ReadonlySet<LiveTopic>, isFallback = false) {
      if (!visible()) return;
      for (const listener of updates.listeners) {
        if ((!isFallback || listener.fallback) && (!changed || listener.topics.some(topic => changed.has(topic)))) {
          listener.refresh(changed ? broadcastDelay : 0);
        }
      }
    }

    function startFallback() {
      if (connected || !visible() || fallback !== undefined) return;
      fallback = window.setTimeout(() => {
        fallback = undefined;
        notify(undefined, true);
        startFallback();
      }, fallbackMs);
    }

    function disconnect() {
      if (stream) stream.close();
      stream = null;
      connected = false;
      updates.setConfirmedTopics(noTopics);
    }

    function connect() {
      if (!visible() || stream) return;
      window.clearTimeout(reconnect);
      startFallback();
      if (typeof EventSource !== "function") return;
      const source = new EventSource("/api/live/events");
      stream = source;
      const ready = () => {
        if (stream !== source || !visible() || connected) return;
        connected = true;
        retryDelay = initialReconnectMs;
        window.clearTimeout(fallback);
        fallback = undefined;
        if (gap) notify();
        else if (authenticated) notify(accessTopic);
        gap = true;
      };
      source.addEventListener("open", ready);
      source.addEventListener("ready", (event: MessageEvent<string>) => {
        if (stream !== source || !visible()) return;
        updates.setConfirmedTopics(readTopics(event));
        ready();
      });
      source.addEventListener("refresh", (event: MessageEvent<string>) => {
        if (stream !== source || !visible()) return;
        const changed = readTopics(event);
        if (changed.size) notify(changed);
      });
      source.addEventListener("error", () => {
        if (stream !== source) return;
        const delay = (connected ? connectedReconnectMs : retryDelay) + Math.random() * reconnectJitterMs;
        if (!connected) retryDelay = Math.min(retryDelay * 2, maxReconnectMs);
        gap = true;
        disconnect();
        startFallback();
        if (visible()) reconnect = window.setTimeout(connect, delay);
      });
    }

    function onVisibility() {
      if (visible()) connect();
      else {
        gap = true;
        disconnect();
        window.clearTimeout(reconnect);
        window.clearTimeout(fallback);
        fallback = undefined;
      }
    }

    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("online", connect);
    onVisibility();
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("online", connect);
      disconnect();
      window.clearTimeout(reconnect);
      window.clearTimeout(fallback);
    };
  }, [sessionKey, updates]);

  return <LiveUpdatesContext.Provider value={updates}>{children}</LiveUpdatesContext.Provider>;
}

const resourceTopics: Readonly<Record<string, readonly LiveTopic[]>> = {
  "/api/staff/applications/search": ["applications"],
  "/api/me/application": ["discord_access"],
  "/api/me/activity": ["activity"],
  "/api/me/ledger": ["activity", "economy"],
  "/api/me/orders": ["economy"],
  "/api/public/rewards": ["economy"],
  "/api/staff/orders": ["economy"],
  "/api/me/giveaways": ["economy"],
  "/api/staff/giveaways": ["economy"],
  "/api/staff/recruitment-report": ["applications", "roster"],
  "/api/staff/audit": ["audit"],
  "/api/staff/tasks": ["task_board"],
  "/api/me/roster": ["roster"],
  "/api/me/majestic-auctions": ["majestic_auctions"],
  "/api/me/majestic-family/members": ["majestic_presence"],
  "/api/admin/majestic-family/members": ["majestic_presence"],
  "/api/admin/majestic-family/ranks": ["majestic_ranks"],
  "/api/admin/capture-replays": ["capture_replays"],
  "/api/me/birthdays": ["roster"],
  "/api/public/news": ["news_public"],
  "/api/public/leaderboard": ["leaderboard"],
};

export function topicsForResource(path: string): readonly LiveTopic[] | undefined {
  const route = path.split("?", 1)[0];
  if (/^\/api\/staff\/applications\/[^/]+$/.test(route)) return ["applications"];
  if (/^\/api\/me\/orders\/[A-Za-z0-9][A-Za-z0-9-]{0,63}$/.test(route)) return ["economy"];
  if (/^\/api\/staff\/tasks\/[a-f0-9-]{36}(?:\/(?:history|comments|work))?$/.test(route)) return ["task_board"];
  if (/^\/api\/staff\/gatherings\/[a-f0-9]{32}$/.test(route)) return ["majestic_presence"];
  if (/^\/api\/public\/news\/[^/]+$/.test(route)) return ["news_public"];
  if (/^\/api\/me\/majestic-auctions\/[a-f0-9]{24}$/.test(route)) return ["majestic_auctions"];
  if (/^\/api\/admin\/capture-replays\/[\w-]{1,80}$/.test(route)) return ["capture_replays", "majestic_presence"];
  return resourceTopics[route];
}
