import type { MeResponse } from "../types";


let csrfToken: string | null = null;

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string, readonly payload?: Record<string, unknown>) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

export function setCsrfToken(value: string | null): void {
  csrfToken = value;
}

export function getCsrfTokenForTest(): string | null {
  return csrfToken;
}

const needsIdempotency = (method: string, path: string) =>
  method !== "GET" && method !== "HEAD" && path !== "/api/auth/logout";

async function responseError(response: Response): Promise<ApiError> {
  const contentType = response.headers.get("content-type") || "";
  if (contentType.includes("application/json")) {
    const data: unknown = await response.json().catch(() => null);
    const payload = data && typeof data === "object" && !Array.isArray(data) ? data as Record<string, unknown> : undefined;
    const message = payload?.error || payload?.message;
    return new ApiError(response.status, typeof message === "string" && message
      ? message : `Запрос завершился с кодом ${response.status}.`, payload);
  }
  const text = await response.text().catch(() => "");
  return new ApiError(response.status, text || `Запрос завершился с кодом ${response.status}.`);
}

export async function apiRequest<T>(path: string, init: RequestInit = {}): Promise<T> {
  const destination = new URL(path, location.origin);
  if (!path.startsWith("/api/") || path.includes("\\") || destination.origin !== location.origin
      || !destination.pathname.startsWith("/api/")) {
    throw new ApiError(400, "Недопустимый путь API.");
  }
  const method = String(init.method || "GET").toUpperCase();
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  if (init.body && !(init.body instanceof FormData) && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (method !== "GET" && method !== "HEAD" && csrfToken && !headers.has("X-CSRF-Token")) {
    headers.set("X-CSRF-Token", csrfToken);
  }
  if (needsIdempotency(method, path) && !headers.has("Idempotency-Key")) {
    headers.set("Idempotency-Key", crypto.randomUUID());
  }

  const response = await fetch(path, {
    ...init,
    method,
    headers,
    credentials: "same-origin",
    redirect: "error",
  });
  if (!response.ok) throw await responseError(response);
  if (response.status === 204) return undefined as T;
  return (await response.json()) as T;
}

export async function loadCurrentUser(signal?: AbortSignal): Promise<MeResponse> {
  const result = await apiRequest<MeResponse>("/api/me", signal ? { signal } : undefined);
  signal?.throwIfAborted();
  setCsrfToken(result.csrf_token);
  return result;
}

export async function jsonMutation<T>(
  path: string,
  method: "POST" | "PUT",
  payload: unknown,
): Promise<T> {
  return apiRequest<T>(path, { method, body: JSON.stringify(payload) });
}
