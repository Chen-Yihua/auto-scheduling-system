import { describe, it, expect, vi } from 'vitest';
import {
  describeError,
  getFriendlyErrorTitle,
  isAlreadyLinkedError,
  isAuthError,
  isNotLinkedError,
  isSuggestionExpiredError,
  isSuggestionOutdatedError,
  logApiError,
} from '~/utils/errorMessages';
import { apiError, httpError } from '~/tests/support/fetchError';

const backendError = (status: number, errorCode: string, detail = '後端說明') => ({
  response: { status },
  data: { error_code: errorCode, detail },
});

describe('getFriendlyErrorTitle', () => {
  it('AC12：RATE_LIMITED 回傳限流訊息，不論狀態碼', () => {
    expect(getFriendlyErrorTitle(backendError(400, 'RATE_LIMITED'), 'XXX 抓取失敗')).toBe(
      '請求太頻繁，請稍後再試',
    );
  });

  it('AC12：沒有 error_code 的 429（例如 Cloud Run 容量爆掉）也回傳限流訊息', () => {
    expect(getFriendlyErrorTitle(httpError(429), 'XXX 抓取失敗')).toBe('請求太頻繁，請稍後再試');
    expect(getFriendlyErrorTitle({ status: 429 }, 'XXX 抓取失敗')).toBe('請求太頻繁，請稍後再試');
  });

  it('其他錯誤（例如 401、500、網路錯誤）維持原本的 fallback 標題', () => {
    expect(getFriendlyErrorTitle(httpError(401), 'XXX 抓取失敗')).toBe('XXX 抓取失敗');
    expect(getFriendlyErrorTitle(backendError(429, 'INTERNAL_ERROR'), 'XXX 抓取失敗')).toBe(
      'XXX 抓取失敗',
    );
    expect(getFriendlyErrorTitle(new Error('network error'), 'XXX 抓取失敗')).toBe('XXX 抓取失敗');
    expect(getFriendlyErrorTitle(undefined, 'XXX 抓取失敗')).toBe('XXX 抓取失敗');
  });
});

describe('getFriendlyErrorTitle：限流帶 Retry-After', () => {
  const rateLimited = (headers?: Record<string, string>) =>
    apiError('RATE_LIMITED', '請求太頻繁，請稍後再試', { headers });

  it('AC39：Retry-After 61 秒 → 約 2 分鐘（無條件進位）', () => {
    expect(getFriendlyErrorTitle(rateLimited({ 'Retry-After': '61' }), 'XXX 失敗')).toBe(
      '請求太頻繁，請在約 2 分鐘後再試',
    );
  });

  it('AC40：Retry-After 30 秒 → 約 1 分鐘', () => {
    expect(getFriendlyErrorTitle(rateLimited({ 'Retry-After': '30' }), 'XXX 失敗')).toBe(
      '請求太頻繁，請在約 1 分鐘後再試',
    );
  });

  it.each([
    ['0', { 'Retry-After': '0' }],
    ['沒帶', undefined],
    ['日期格式', { 'Retry-After': 'Wed, 21 Oct 2026 07:28:00 GMT' }],
    ['負數', { 'Retry-After': '-5' }],
    ['小數', { 'Retry-After': '1.5' }],
  ])('AC41：Retry-After %s → 照現在顯示「請稍後再試」', (_label, headers) => {
    expect(getFriendlyErrorTitle(rateLimited(headers), 'XXX 失敗')).toBe('請求太頻繁，請稍後再試');
  });

  it('AC42：沒有 error_code 的 429 帶 Retry-After 也照現在顯示，不換算成分鐘', () => {
    expect(
      getFriendlyErrorTitle(
        httpError(429, undefined, { headers: { 'Retry-After': '120' } }),
        'XXX 失敗',
      ),
    ).toBe('請求太頻繁，請稍後再試');
  });
});

describe('依 error_code 判斷原因，不看狀態碼', () => {
  it('AC12：REAUTH_REQUIRED 才要重新連結；沒有 error_code 的 401 不算', () => {
    expect(isAuthError(backendError(401, 'REAUTH_REQUIRED'))).toBe(true);
    expect(isAuthError(backendError(500, 'REAUTH_REQUIRED'))).toBe(true);
    expect(isAuthError(backendError(401, 'RATE_LIMITED'))).toBe(false);
    expect(isAuthError(httpError(401))).toBe(false);
  });

  it('AC1、AC12：NOT_LINKED 才是尚未連結；Google 限流的 400 不算（#59）', () => {
    expect(isNotLinkedError(backendError(400, 'NOT_LINKED'))).toBe(true);
    expect(isNotLinkedError(backendError(400, 'RATE_LIMITED'))).toBe(false);
    expect(isNotLinkedError(httpError(400))).toBe(false);
  });

  it('AC12：ALREADY_EXISTS 是已綁定，SUGGESTION_EXPIRED 是建議過期，兩者都是 409 也分得開', () => {
    expect(isAlreadyLinkedError(backendError(409, 'ALREADY_EXISTS'))).toBe(true);
    expect(isAlreadyLinkedError(backendError(409, 'SUGGESTION_EXPIRED'))).toBe(false);
    expect(isSuggestionExpiredError(backendError(409, 'SUGGESTION_EXPIRED'))).toBe(true);
    expect(isSuggestionExpiredError(backendError(409, 'ALREADY_EXISTS'))).toBe(false);
    expect(isAlreadyLinkedError(httpError(409))).toBe(false);
  });
});

describe('isSuggestionOutdatedError', () => {
  it('issue-238-task-fields-changed AC8：SUGGESTION_OUTDATED 與 SUGGESTION_EXPIRED 都是 409，各自的判斷函式分得開', () => {
    const outdated = backendError(409, 'SUGGESTION_OUTDATED');
    const expired = backendError(409, 'SUGGESTION_EXPIRED');
    expect(isSuggestionOutdatedError(outdated)).toBe(true);
    expect(isSuggestionOutdatedError(expired)).toBe(false);
    expect(isSuggestionExpiredError(outdated)).toBe(false);
  });
});

describe('describeError', () => {
  it('AC12：其他 error_code → 原本的說明後面附加後端的 detail（不取代）', () => {
    expect(
      describeError(
        backendError(502, 'UPSTREAM_ERROR', 'Google 暫時無法處理請求'),
        '請稍後再試一次',
      ),
    ).toBe('請稍後再試一次\nGoogle 暫時無法處理請求');
    expect(describeError(backendError(401, 'INVALID_CREDENTIALS', 'GitHub token 無效'))).toBe(
      'GitHub token 無效',
    );
  });

  it('AC12：沒有 error_code（Cloud Run、網路錯誤）或限流 → 只用原本的說明', () => {
    expect(
      describeError({ response: { status: 500 }, data: { detail: '不是本後端的' } }, '原本的說明'),
    ).toBe('原本的說明');
    expect(describeError(new Error('network'), '原本的說明')).toBe('原本的說明');
    expect(describeError(backendError(400, 'RATE_LIMITED'), '原本的說明')).toBe('原本的說明');
  });

  it('422 的 detail 是陣列，不附加', () => {
    const error = {
      response: { status: 422 },
      data: { error_code: 'VALIDATION_ERROR', detail: [{ msg: 'Field required' }] },
    };
    expect(describeError(error, '原本的說明')).toBe('原本的說明');
  });
});

describe('logApiError', () => {
  it('AC17：只記 status 與 error_code，不印出錯誤物件（裡面有 request body 與 Authorization header）', () => {
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    const error = apiError('INVALID_CREDENTIALS', 'x', {
      options: { body: { apiKey: 'ghp_secret' }, headers: { Authorization: 'Bearer jwt-secret' } },
    });

    logApiError('儲存失敗', error);

    expect(spy).toHaveBeenCalledWith('儲存失敗', {
      status: 400,
      error_code: 'INVALID_CREDENTIALS',
    });
    expect(JSON.stringify(spy.mock.calls)).not.toContain('ghp_secret');
    expect(JSON.stringify(spy.mock.calls)).not.toContain('jwt-secret');
    spy.mockRestore();
  });
});
