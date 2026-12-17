/**
 * Minimal typed API client for the ReceptiAI FastAPI backend.
 *
 * Design notes / limitations:
 * - Session credentials live exclusively in HttpOnly cookies
 *   (`credentials: "include"`). Nothing secret is stored in
 *   localStorage/sessionStorage or URLs.
 * - CSRF: the backend issues an `X-CSRF-Token` response header (also on
 *   error responses). The token is HMAC-bound to the session credential
 *   cookie and is held in module memory only. On a fresh page load the
 *   in-memory token is empty while the cookie persists, so the first
 *   request can receive a 403; the client captures the token from that
 *   response and retries the request exactly once.
 * - If two chat requests race before the first response returns, the
 *   second may also 403 once and retry — acceptable for F1; revisit if
 *   concurrent submissions become common.
 */

import type {
  ChatRequest,
  ChatResponse,
  ConversationHistoryResponse,
  PublicBusinessResponse,
} from "./types";

const API_BASE_URL = process.env.NEXT_PUBLIC_API_BASE_URL ?? "";

let csrfToken: string | null = null;

export class ApiError extends Error {
  readonly status: number;
  readonly detail: string;
  readonly retryAfter: string | null;

  constructor(status: number, detail: string, retryAfter: string | null = null) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.detail = detail;
    this.retryAfter = retryAfter;
  }
}

export interface ApiResult<T> {
  data: T;
  status: number;
  idempotencyReplayed: boolean;
  retryAfter: string | null;
}

interface RequestOptions {
  method?: "GET" | "POST";
  body?: unknown;
  idempotencyKey?: string;
}

function extractDetail(payload: unknown, fallback: string): string {
  if (
    payload !== null &&
    typeof payload === "object" &&
    "detail" in payload &&
    typeof (payload as { detail: unknown }).detail === "string"
  ) {
    return (payload as { detail: string }).detail;
  }
  return fallback;
}

async function apiRequest<T>(
  path: string,
  options: RequestOptions = {},
  retried = false,
): Promise<ApiResult<T>> {
  const headers: Record<string, string> = {
    Accept: "application/json",
  };
  if (options.body !== undefined) {
    headers["Content-Type"] = "application/json";
  }
  if (csrfToken) {
    headers["X-CSRF-Token"] = csrfToken;
  }
  if (options.idempotencyKey) {
    headers["Idempotency-Key"] = options.idempotencyKey;
  }

  const response = await fetch(`${API_BASE_URL}${path}`, {
    method: options.method ?? "GET",
    credentials: "include",
    headers,
    body:
      options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });

  const issuedToken = response.headers.get("X-CSRF-Token");
  if (issuedToken) {
    csrfToken = issuedToken;
  }

  // First request after a page reload has a stale (absent) in-memory CSRF
  // token while the session cookie persists. The backend rejects with 403
  // but still issues a fresh token on the error response — capture it and
  // retry once.
  if (response.status === 403 && issuedToken && !retried) {
    return apiRequest<T>(path, options, true);
  }

  const payload: unknown = await response.json().catch(() => null);

  if (!response.ok) {
    throw new ApiError(
      response.status,
      extractDetail(payload, `Request failed with status ${response.status}`),
      response.headers.get("Retry-After"),
    );
  }

  return {
    data: payload as T,
    status: response.status,
    idempotencyReplayed: response.headers.get("Idempotency-Replayed") === "true",
    retryAfter: response.headers.get("Retry-After"),
  };
}

export function getPublicBusiness(
  slug: string,
): Promise<ApiResult<PublicBusinessResponse>> {
  return apiRequest<PublicBusinessResponse>(
    `/businesses/public/${encodeURIComponent(slug)}`,
  );
}

export function sendChatMessage(
  request: ChatRequest,
  idempotencyKey: string,
): Promise<ApiResult<ChatResponse>> {
  return apiRequest<ChatResponse>("/chat/", {
    method: "POST",
    body: request,
    idempotencyKey,
  });
}

export function getConversationHistory(
  slug: string,
): Promise<ApiResult<ConversationHistoryResponse>> {
  return apiRequest<ConversationHistoryResponse>(
    `/chat/history?business_slug=${encodeURIComponent(slug)}`,
  );
}
