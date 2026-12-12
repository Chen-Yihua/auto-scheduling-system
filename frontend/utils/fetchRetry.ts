// 瀏覽器端呼叫本後端時的重送規則（取代 ofetch 預設只看狀態碼的自動重送）。
// 暫時性錯誤才重送、總共最多 3 次；限流時等 Retry-After 的秒數再重送，要等超過 10 秒就不重送。
// 非本後端的請求不套用，維持 ofetch 的預設。
// 只重送 GET、帶 Idempotency-Key 的 POST，以及設了 resendSafe 的 POST。
// 由 plugins/backendFetchRetry.client.ts 掛到 globalThis.$fetch
import type { FetchContext, FetchOptions } from 'ofetch';

declare module 'ofetch' {
  interface FetchOptions {
    // 重送也不會重複寫入、但沒有 Idempotency-Key 的 POST（例如立即同步）設成 true
    resendSafe?: boolean;
  }
}

export const MAX_ATTEMPTS = 3;
const RETRY_DELAYS_MS = [500, 1000];
// 和後端 core/upstream_errors.py 的 MAX_RATE_LIMIT_WAIT_SECONDS 相同：要等更久就讓使用者稍後再試
const MAX_RATE_LIMIT_WAIT_MS = 10_000;

// 重送可能成功的原因：本後端暫時不能用，或外部服務逾時。UPSTREAM_ERROR 不算：同一個 code 也涵蓋外部的 4xx，前端分不出是不是暫時性的
const TRANSIENT_ERROR_CODES = new Set(['SERVICE_UNAVAILABLE', 'UPSTREAM_TIMEOUT']);
// 沒有 error_code 的 502、503、504 是 Cloud Run 冷啟動或過載
const TRANSIENT_STATUSES_WITHOUT_CODE = new Set([502, 503, 504]);

function normalizedBasePath(pathname: string): string {
  return pathname.endsWith('/') ? pathname : `${pathname}/`;
}

// 不用 startsWith(apiBaseUrl)：https://api.example.com.evil.com 這類網址會被誤判
export function isBackendRequest(url: string, apiBaseUrl: string, currentHref: string): boolean {
  let request: URL;
  let base: URL;
  try {
    request = new URL(url, currentHref);
    base = new URL(apiBaseUrl);
  } catch {
    return false;
  }
  if (request.origin !== base.origin) return false;
  const basePath = normalizedBasePath(base.pathname);
  return request.pathname === basePath.replace(/\/$/, '') || request.pathname.startsWith(basePath);
}

export interface RetryInput {
  method: string;
  hasIdempotencyKey: boolean;
  resendSafe?: boolean;
  // 沒有收到回應時是 undefined
  status?: number;
  errorCode?: string;
  retryAfter?: string | null;
  // 包括剛失敗的這一次，已經送出幾次
  attempt: number;
}

export type RetryDecision = { retry: false } | { retry: true; delayMs: number };

// 請求沒有進到本後端的程式：沒收到回應，或 Cloud Run 自己回的 502、503、504
function didNotReachBackend(status: number | undefined, errorCode: string | undefined): boolean {
  if (status === undefined) return true;
  return !errorCode && TRANSIENT_STATUSES_WITHOUT_CODE.has(status);
}

function isTransient(status: number | undefined, errorCode: string | undefined): boolean {
  if (didNotReachBackend(status, errorCode)) return true;
  return errorCode !== undefined && TRANSIENT_ERROR_CODES.has(errorCode);
}

function canResend(input: RetryInput): boolean {
  if (input.method === 'GET') return true;
  // 帶 Idempotency-Key 的 POST 重送不會重複建立
  return input.method === 'POST' && (input.hasIdempotencyKey || input.resendSafe === true);
}

function shouldResend(input: RetryInput): boolean {
  // 後端已經重試過外部服務，前端再重送會讓次數相乘，所以 resendSafe 的 POST 只在請求沒進到後端時重送
  if (input.method === 'POST' && !input.hasIdempotencyKey) {
    return didNotReachBackend(input.status, input.errorCode);
  }
  return isTransient(input.status, input.errorCode);
}

// 沒有 Retry-After 或不是秒數時回 undefined
function retryAfterMs(value: string | null | undefined): number | undefined {
  const trimmed = value?.trim() ?? '';
  return /^\d+$/.test(trimmed) ? Number(trimmed) * 1000 : undefined;
}

export function decideRetry(input: RetryInput): RetryDecision {
  if (input.attempt >= MAX_ATTEMPTS) return { retry: false };
  if (!canResend(input)) return { retry: false };
  const retryAfter = retryAfterMs(input.retryAfter);
  // 被限流的請求沒有被處理，重送不會重複寫入；沒給秒數就不知道要等多久，不重送
  if (input.status === 429) {
    return retryAfter !== undefined && retryAfter <= MAX_RATE_LIMIT_WAIT_MS
      ? { retry: true, delayMs: retryAfter }
      : { retry: false };
  }
  if (!shouldResend(input)) return { retry: false };
  const baseDelay = RETRY_DELAYS_MS[input.attempt - 1] ?? 0;
  return { retry: true, delayMs: Math.max(baseDelay, retryAfter ?? 0) };
}

// 重送時 ofetch 會把整個 options 複製一份，所以已送出的次數記在 options 上
const ATTEMPT_FIELD = 'backendRetryAttempt';
type RetryOptions = FetchOptions & { [ATTEMPT_FIELD]?: number };

function requestUrl(request: FetchContext['request']): string {
  return typeof request === 'string' ? request : request.url;
}

function errorCodeOf(data: unknown): string | undefined {
  // 非 JSON 的回應 _data 是字串，當成沒有 error_code
  if (!data || typeof data !== 'object') return undefined;
  const code = (data as { error_code?: unknown }).error_code;
  return typeof code === 'string' ? code : undefined;
}

// ofetch 的 hook 不能回傳新的回應，只能設定 retry、retryStatusCodes、retryDelay，由 ofetch 在 onError 讀
function applyRetryDecision(
  context: FetchContext,
  apiBaseUrl: string,
  currentHref: () => string,
): void {
  if (!isBackendRequest(requestUrl(context.request), apiBaseUrl, currentHref())) return;
  const options = context.options as RetryOptions;
  const attempt = options[ATTEMPT_FIELD] ?? 1;
  const decision = decideRetry({
    method: (options.method ?? 'GET').toUpperCase(),
    hasIdempotencyKey: new Headers(options.headers).has('Idempotency-Key'),
    resendSafe: options.resendSafe === true,
    status: context.response?.status,
    errorCode: errorCodeOf(context.response?._data),
    retryAfter: context.response?.headers.get('Retry-After'),
    attempt,
  });
  if (!decision.retry) {
    options.retry = false;
    return;
  }
  options.retry = 1;
  // 沒有收到回應時 ofetch 以 500 判斷要不要重送
  options.retryStatusCodes = [context.response?.status ?? 500];
  options.retryDelay = decision.delayMs;
  options[ATTEMPT_FIELD] = attempt + 1;
}

// 傳給 $fetch.create；不設 retry、retryStatusCodes、retryDelay 的預設值，非本後端的請求才會維持 ofetch 的預設
export function backendRetryFetchOptions(
  apiBaseUrl: string,
  currentHref: () => string,
): FetchOptions {
  const hook = (context: FetchContext) => applyRetryDecision(context, apiBaseUrl, currentHref);
  return { onRequestError: hook, onResponseError: hook };
}
