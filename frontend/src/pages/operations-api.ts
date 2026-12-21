import { useRef, useState } from "react";
import { ApiError, apiRequest } from "../api/client";
import { getErrorMessage } from "../lib";

export const prizeLabels = {
  first: "1-е место", second: "2-е место", third: "3-е место", market: "Разбор рынка", site: "Улучшение GOD",
};
export type PrizeSlot = keyof typeof prizeLabels;
export const prizeSlots = Object.keys(prizeLabels) as PrizeSlot[];

export const stateLabels = {
  draft: "Черновик", scheduled: "Запланировано", active: "Идёт сейчас", ended: "Ждёт подведения итогов",
  finalized: "Итоги подведены", cancelled: "Отменено",
};

export interface DraftFields {
  title: string;
  starts_at: string;
  ends_at: string;
  channel_ids: string[];
  voice_step_minutes: number;
  voice_max_points: number;
  box_loading_points_per_day?: number;
  marathon_evidence_enabled?: boolean;
  prizes: Record<PrizeSlot, number>;
}

export interface Operation extends DraftFields {
  id: string;
  state: keyof typeof stateLabels;
}

export interface Channel { id: string; name: string; url?: string }

export interface Review {
  challenge_evenings: number;
  duo: boolean;
  frame: boolean;
  market: boolean;
  site: boolean;
  market_merit: number;
  site_merit: number;
  marathon_evidence_version?: string;
}

export interface MarathonPost {
  url: string;
  posted_at: string;
}

export const discordMessage = /^https:\/\/discord\.com\/channels\/[1-9]\d{16,19}\/[1-9]\d{16,19}\/[1-9]\d{16,19}$/;

export interface ResultRow extends Review {
  user_id: string;
  display_name?: string;
  voice_seconds: number;
  voice_points: number;
  gatherings: number;
  gathering_points: number;
  box_loading_days?: number;
  box_loading_points?: number;
  score: number;
  qualified: boolean;
  reviewed?: boolean;
  submitted_at: string | null;
  ticket_id?: string | null;
  marathon_posts?: MarathonPost[];
  marathon_evidence_pending?: boolean;
}

export interface Winner {
  slot: PrizeSlot;
  user_id: string;
  display_name?: string;
  amount: number;
  paid_at: string | null;
}

export interface OperationsResponse {
  operations: Operation[];
  voice_channels?: Channel[];
  preset?: Partial<DraftFields>;
}

export const qualificationIssueMessages = {
  confirmed_gathering_missing: "Нужен один подтверждённый сбор. Статус каждого сбора и начисление видны ниже.",
  submission_missing: "Нужно отправить заявку на это мероприятие с разбором Маркета или предложением по сайту или боту.",
  submission_awaiting_review: "Заявка отправлена. Организатор ещё проверяет задания для зачёта.",
  evidence_not_approved: "Проверка завершена. Для зачёта пока нет подтверждённого разбора Маркета или предложения по сайту или боту.",
  family_role_not_confirmed_at_finalization: "Семейная роль FQ не была подтверждена в Discord при подведении итогов.",
  operation_not_started: "Мероприятие ещё не началось.",
  operation_cancelled: "Мероприятие отменено.",
};

export type QualificationIssue = keyof typeof qualificationIssueMessages;

export interface GatheringProgress {
  id: string;
  gathering_id?: string | null;
  title: string;
  starts_at: string;
  status: "confirmed" | "pending" | "not_confirmed" | "limit_reached";
  points: number;
  source: "capture" | "voice" | "manual" | null;
  kind?: "gathering" | "box_loading";
  discord_url?: string | null;
  voice_name?: string | null;
  voice_url?: string | null;
}

export interface UnlinkedCaptureAttendance {
  match_id: number;
  starts_at: string;
  opponent: string;
  discord_url: string | null;
  static_ids: string[];
}

export interface OperationDetail {
  operation: Operation;
  rows: ResultRow[];
  me?: ResultRow;
  qualification_issues?: QualificationIssue[];
  gathering_progress?: GatheringProgress[];
  attendance_review?: {
    participant: { user_id: string; display_name?: string };
    gatherings: GatheringProgress[];
  };
  unlinked_capture_attendance?: UnlinkedCaptureAttendance[];
  winners?: Winner[];
  voice_channels?: Channel[];
  marathon_url?: string | null;
}

const moscowTime = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "medium", timeStyle: "short", timeZone: "Europe/Moscow",
});

export function timeLabel(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? "—" : `${moscowTime.format(date)} МСК`;
}

export function moscowInput(value: string) {
  const time = Date.parse(value);
  if (!Number.isFinite(time)) return "";
  return new Date(time + 3 * 3_600_000).toISOString().slice(0, 16);
}

export function moscowToUtc(value: string) {
  return new Date(`${value}:00+03:00`).toISOString();
}

export function operationHref(staff: boolean, id?: string, action?: "new" | "copy") {
  const query = new URLSearchParams();
  if (staff) query.set("staff", "1");
  if (id) query.set("event", id);
  if (action) query.set(action, "1");
  return `/operations.html${query.size ? `?${query}` : ""}`;
}

export function useOperationWrite() {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const request = useRef<{ fingerprint: string; key: string } | null>(null);
  const busy = useRef(false);

  async function write<T>(path: string, method: "POST" | "PUT", payload: unknown, evidenceFingerprint?: string) {
    if (busy.current) return undefined;
    const body = payload instanceof FormData ? payload : JSON.stringify(payload);
    const fingerprint = JSON.stringify([path, method, evidenceFingerprint ?? body]);
    if (request.current?.fingerprint !== fingerprint) request.current = { fingerprint, key: crypto.randomUUID() };
    busy.current = true;
    setPending(true);
    setError("");
    try {
      const result = await apiRequest<T>(path, {
        method, body, headers: { "Idempotency-Key": request.current.key }, signal: AbortSignal.timeout(25_000),
      });
      request.current = null;
      return result;
    } catch (failure) {
      if (failure instanceof ApiError && failure.status < 500 && ![408, 425, 429].includes(failure.status)) {
        request.current = null;
      }
      setError(failure instanceof DOMException && failure.name === "TimeoutError"
        ? "Сервер не подтвердил действие. Можно повторить." : getErrorMessage(failure));
      return undefined;
    } finally {
      busy.current = false;
      setPending(false);
    }
  }

  return { write, pending, error };
}
