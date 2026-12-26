// 假的 $fetch 錯誤：用 ofetch 自己的 createFetchError 產生，status、data、response 的形狀跟正式環境的 $fetch 丟出的一樣
import { createFetchError, type FetchContext, type FetchError } from 'ofetch';

// 對應後端 core/errors.py 的 STATUS_BY_ERROR_CODE：假錯誤的狀態碼要跟後端實際回的一致
const STATUS_BY_ERROR_CODE = {
  INVALID_REQUEST: 400,
  INVALID_CREDENTIALS: 400,
  UNAUTHENTICATED: 401,
  NOT_FOUND: 404,
  NOT_LINKED: 409,
  REAUTH_REQUIRED: 409,
  ALREADY_EXISTS: 409,
  SUGGESTION_EXPIRED: 409,
  SUGGESTION_OUTDATED: 409,
  IDEMPOTENCY_KEY_REUSED: 409,
  REQUEST_IN_PROGRESS: 409,
  VALIDATION_ERROR: 422,
  RATE_LIMITED: 429,
  INTERNAL_ERROR: 500,
  UPSTREAM_ERROR: 502,
  SERVICE_UNAVAILABLE: 503,
  UPSTREAM_TIMEOUT: 504,
} as const;

export type ErrorCode = keyof typeof STATUS_BY_ERROR_CODE;

interface ErrorInit {
  headers?: HeadersInit;
  /** 送出請求時的 options（含 body、headers）；正式環境的 FetchError 也帶著，測試 log 不能印出它 */
  options?: Record<string, unknown>;
}

/** 後端回 { detail, error_code } 的錯誤，狀態碼照後端的對照表。 */
export function apiError(
  errorCode: ErrorCode,
  detail = '後端的說明',
  init: ErrorInit = {},
): FetchError {
  return httpError(STATUS_BY_ERROR_CODE[errorCode], { detail, error_code: errorCode }, init);
}

/** 指定狀態碼與回應內容的錯誤，例如沒有 error_code 的回應，或刻意跟對照表不一致的狀態碼。 */
export function httpError(
  status: number,
  data?: unknown,
  { headers, options = {} }: ErrorInit = {},
): FetchError {
  const response = Object.assign(new Response(null, { status, headers }), { _data: data });
  return createFetchError({ request: '/api', options, response } as unknown as FetchContext);
}
