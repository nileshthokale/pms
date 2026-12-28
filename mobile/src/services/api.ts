import { Capacitor, CapacitorHttp, type HttpResponse } from '@capacitor/core';
import { API_BASE, LIST_PAGE_SIZE } from '../config';
import type {
  AlertsResponse,
  BillDetailResponse,
  BillsResponse,
  BillShareType,
  ConnectPayload,
  ConnectResponse,
  DeviceTraits,
  LocationFix,
  OutstandingResponse,
  OwnerStatusResponse,
  PartyLedgerResponse,
  PartyType,
  ReportsResponse,
  ServerPingResult,
  StockFilter,
  StockResponse,
  SummaryResponse,
} from '../types';
import {
  clearEndpointCaches,
  readEndpointCache,
  writeEndpointCache,
} from '../utils/storage';

export type ApiErrorKind =
  | 'unauthorized'
  | 'revoked'
  | 'expired'
  | 'limit'
  | 'rate_limit'
  | 'network'
  | 'not_found'
  | 'server';

export class ApiError extends Error {
  readonly status: number;
  readonly kind: ApiErrorKind;
  readonly errorCode: string | null;
  readonly errorType: string | null;
  readonly retried: boolean;

  constructor(
    message: string,
    status: number,
    kind: ApiErrorKind,
    meta: { errorCode?: string | null; errorType?: string | null; retried?: boolean } = {}
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.kind = kind;
    this.errorCode = meta.errorCode ?? null;
    this.errorType = meta.errorType ?? null;
    this.retried = Boolean(meta.retried);
  }
}

export interface FetchResult<T> {
  data: T;
  fromCache: boolean;
  cachedAt: string | null;
}

export const REQUEST_TIMEOUT_MS = 15000;
export const NETWORK_RETRY_DELAY_MS = 2000;

export interface NormalizedHttpResponse {
  status: number;
  ok: boolean;
  statusText: string;
  bodyText: string;
  parsedJson: unknown;
  hasParsedJson: boolean;
  getHeader(name: string): string | null;
}

export interface HttpTransportAdapter {
  isNative(): boolean;
  request(params: {
    url: string;
    method: 'GET' | 'POST';
    headers: Record<string, string>;
    body?: unknown;
    timeoutMs: number;
  }): Promise<NormalizedHttpResponse>;
}

let testTransportOverride: HttpTransportAdapter | null = null;
let nativeRequestInvokerOverride: ((options: Parameters<typeof CapacitorHttp.request>[0]) => Promise<HttpResponse>) | null = null;
let retryDelayMsOverride: number | null = null;

export function setHttpTransportForTests(adapter: HttpTransportAdapter | null): void {
  testTransportOverride = adapter;
}

export function setNativeHttpInvokerForTests(
  invoker: ((options: Parameters<typeof CapacitorHttp.request>[0]) => Promise<HttpResponse>) | null
): void {
  nativeRequestInvokerOverride = invoker;
}

export function setNetworkRetryDelayForTests(delayMs: number | null): void {
  retryDelayMsOverride = delayMs;
}

export function getApiBaseHost(): string {
  try {
    return new URL(API_BASE).host || API_BASE;
  } catch {
    return API_BASE.replace(/^https?:\/\//i, '').split('/')[0] || API_BASE;
  }
}

export function getActiveTransportKind(): 'native_http' | 'web_fetch' {
  if (testTransportOverride) {
    return testTransportOverride.isNative() ? 'native_http' : 'web_fetch';
  }
  try {
    return Capacitor.isNativePlatform() ? 'native_http' : 'web_fetch';
  } catch {
    return 'web_fetch';
  }
}

function sleep(ms: number): Promise<void> {
  if (ms <= 0) return Promise.resolve();
  return new Promise((resolve) => globalThis.setTimeout(resolve, ms));
}

function getHeaderCaseInsensitive(
  headers: Record<string, string> | undefined,
  name: string
): string | null {
  if (!headers) return null;
  const target = name.toLowerCase();
  for (const [k, v] of Object.entries(headers)) {
    if (k.toLowerCase() === target && v != null) {
      return String(v);
    }
  }
  return null;
}

function normalizeCapacitorResponse(res: HttpResponse): NormalizedHttpResponse {
  const status = Number(res?.status || 0);
  const raw = res?.data;
  let parsedJson: unknown = undefined;
  let hasParsedJson = false;
  let bodyText = '';

  if (typeof raw === 'string') {
    bodyText = raw;
    if (raw.trim().startsWith('{') || raw.trim().startsWith('[')) {
      try {
        parsedJson = JSON.parse(raw);
        hasParsedJson = true;
      } catch {
        hasParsedJson = false;
      }
    }
  } else if (raw !== undefined && raw !== null) {
    parsedJson = raw;
    hasParsedJson = true;
    try {
      bodyText = JSON.stringify(raw);
    } catch {
      bodyText = String(raw);
    }
  }

  return {
    status,
    ok: status >= 200 && status < 300,
    statusText: '',
    bodyText,
    parsedJson,
    hasParsedJson,
    getHeader: (name) => getHeaderCaseInsensitive(res?.headers, name),
  };
}

async function normalizeFetchResponse(res: Response): Promise<NormalizedHttpResponse> {
  let bodyText = '';
  let parsedJson: unknown = undefined;
  let hasParsedJson = false;
  try {
    bodyText = await res.text();
    if (bodyText.trim()) {
      parsedJson = JSON.parse(bodyText);
      hasParsedJson = true;
    }
  } catch {
    hasParsedJson = false;
  }

  return {
    status: res.status,
    ok: res.ok,
    statusText: res.statusText || '',
    bodyText,
    parsedJson,
    hasParsedJson,
    getHeader: (name) => res.headers?.get?.(name) ?? null,
  };
}

const defaultHttpTransport: HttpTransportAdapter = {
  isNative() {
    try {
      return Capacitor.isNativePlatform();
    } catch {
      return false;
    }
  },
  async request({ url, method, headers, body, timeoutMs }) {
    if (this.isNative()) {
      const invoker =
        nativeRequestInvokerOverride ||
        ((opts: Parameters<typeof CapacitorHttp.request>[0]) => CapacitorHttp.request(opts));
      const nativeRes = await invoker({
        url,
        method,
        headers,
        ...(body !== undefined ? { data: body } : {}),
        connectTimeout: timeoutMs,
        readTimeout: timeoutMs,
      });
      return normalizeCapacitorResponse(nativeRes);
    }

    const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    let timedOut = false;
    const timer = controller
      ? globalThis.setTimeout(() => {
          timedOut = true;
          controller.abort();
        }, timeoutMs)
      : null;

    try {
      const fetchRes = await fetch(url, {
        method,
        headers,
        ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
        ...(controller ? { signal: controller.signal } : {}),
      });
      return await normalizeFetchResponse(fetchRes);
    } catch (err) {
      if (timedOut || (err instanceof DOMException && err.name === 'AbortError')) {
        const timeoutErr = new Error('ABORT_TIMEOUT');
        timeoutErr.name = 'AbortError';
        throw timeoutErr;
      }
      throw err;
    } finally {
      if (timer !== null) {
        globalThis.clearTimeout(timer);
      }
    }
  },
};

export function formatHttpErrorMessage(err: ApiError): string {
  if (err.status === 429) {
    return err.message;
  }
  if (err.status > 0 && !err.message.includes(String(err.status))) {
    return `${err.message} (HTTP ${err.status})`;
  }
  return err.message;
}

function classifyTransportException(
  err: unknown,
  networkMessage: string,
  retried: boolean
): ApiError {
  if (err instanceof ApiError) {
    return err;
  }
  const errObj = (err && typeof err === 'object' ? err : {}) as {
    name?: unknown;
    code?: unknown;
    message?: unknown;
  };
  const errName = errObj.name ? String(errObj.name) : null;
  const errCode = errObj.code ? String(errObj.code) : null;
  const rawMsg = errObj.message ? String(errObj.message).trim() : '';
  const lower = rawMsg.toLowerCase();

  if (errName === 'AbortError' || lower.includes('timeout') || lower.includes('timed out')) {
    return new ApiError(
      'Request timed out. Please check your internet connection and retry.',
      0,
      'network',
      { errorCode: errCode || 'TIMEOUT', errorType: errName || 'TimeoutError', retried }
    );
  }

  const isGenericFetch =
    !rawMsg ||
    lower === 'failed to fetch' ||
    lower.includes('networkerror when attempting to fetch') ||
    lower === 'load failed';

  return new ApiError(
    isGenericFetch ? networkMessage : `${networkMessage} (${rawMsg})`,
    0,
    'network',
    { errorCode: errCode, errorType: errName || 'NetworkError', retried }
  );
}

async function executeHttpRequest(params: {
  path: string;
  method: 'GET' | 'POST';
  headers?: Record<string, string>;
  body?: unknown;
  timeoutMs?: number;
  networkMessage?: string;
  retryOnNetworkError?: boolean;
}): Promise<{ res: NormalizedHttpResponse; retried: boolean }> {
  const {
    path,
    method,
    headers = {},
    body,
    timeoutMs = REQUEST_TIMEOUT_MS,
    networkMessage = 'Unable to reach server. Please check your internet connection.',
    retryOnNetworkError = true,
  } = params;
  const adapter = testTransportOverride || defaultHttpTransport;
  const url = `${API_BASE}${path}`;
  const retryDelay = retryDelayMsOverride ?? NETWORK_RETRY_DELAY_MS;

  let attempt = 0;
  while (true) {
    try {
      const res = await adapter.request({
        url,
        method,
        headers,
        body,
        timeoutMs,
      });
      if (!res || typeof res.status !== 'number') {
        throw new Error('Empty transport response');
      }
      return { res, retried: attempt > 0 };
    } catch (err) {
      if (retryOnNetworkError && attempt === 0) {
        attempt += 1;
        await sleep(retryDelay);
        continue;
      }
      throw classifyTransportException(err, networkMessage, attempt > 0);
    }
  }
}

function retryWaitMessageFromHeaders(res: NormalizedHttpResponse): string {
  const retryHeader = res.getHeader('Retry-After');
  const retrySeconds = retryHeader ? Number.parseInt(retryHeader, 10) : Number.NaN;
  const waitMins =
    Number.isFinite(retrySeconds) && retrySeconds > 0
      ? Math.max(1, Math.ceil(retrySeconds / 60))
      : 15;
  return `Too many attempts. Wait ${waitMins} ${waitMins === 1 ? 'minute' : 'minutes'}.`;
}

function parseErrorDetail(res: NormalizedHttpResponse): string {
  if (res.hasParsedJson && res.parsedJson && typeof res.parsedJson === 'object') {
    const body = res.parsedJson as {
      detail?: unknown;
      message?: unknown;
      reason?: unknown;
    };
    if (typeof body?.detail === 'string' && body.detail.trim()) {
      return body.detail.trim();
    }
    if (Array.isArray(body?.detail) && body.detail.length > 0) {
      const parts = body.detail
        .map((entry) => {
          if (typeof entry === 'string') return entry.trim();
          if (entry && typeof entry === 'object' && 'msg' in entry) {
            const msg = String((entry as { msg?: unknown }).msg || '').trim();
            return msg.replace(/^Value error,\s*/i, '');
          }
          return '';
        })
        .filter(Boolean);
      if (parts.length > 0) {
        return parts.join('; ');
      }
    }
    if (typeof body?.reason === 'string' && body.reason.trim()) {
      return body.reason.trim();
    }
    if (typeof body?.message === 'string' && body.message.trim()) {
      return body.message.trim();
    }
  }
  if (res.status === 429) {
    return retryWaitMessageFromHeaders(res);
  }
  return res.statusText || `HTTP ${res.status}`;
}

function normalizeHttpErrorDetail(
  status: number,
  detail: string,
  res: NormalizedHttpResponse
): string {
  if (status === 429) {
    const lower = detail.toLowerCase();
    if (!detail.trim() || lower === 'too many requests; retry later' || lower.startsWith('http 429')) {
      return retryWaitMessageFromHeaders(res);
    }
  }
  return detail;
}

function classifyHttpError(status: number, detail: string): ApiErrorKind {
  const lower = detail.toLowerCase();
  if (status === 401) return 'unauthorized';
  if (status === 403) {
    if (lower.includes('expir')) return 'expired';
    return 'revoked';
  }
  if (status === 404) return 'not_found';
  if (status === 409) return 'limit';
  if (status === 429) return 'rate_limit';
  return 'server';
}

export async function pingOwnerServer(): Promise<ServerPingResult> {
  const host = getApiBaseHost();
  const transport = getActiveTransportKind();
  try {
    const { res } = await executeHttpRequest({
      path: '/owner/status',
      method: 'GET',
      headers: { Accept: 'application/json' },
      timeoutMs: 6000,
      networkMessage: 'Server unreachable',
      retryOnNetworkError: false,
    });
    return {
      reachable: res.status > 0,
      status: res.status,
      host,
      transport,
      errorType: null,
      errorMessage: null,
    };
  } catch (err) {
    const apiErr = classifyTransportException(err, 'Server unreachable', false);
    return {
      reachable: false,
      status: 0,
      host,
      transport,
      errorType: apiErr.errorType || 'NetworkError',
      errorMessage: apiErr.message,
    };
  }
}

export async function connectOwnerPhone(
  payload: ConnectPayload
): Promise<ConnectResponse> {
  const { res, retried } = await executeHttpRequest({
    path: '/owner/connect',
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'application/json',
    },
    body: payload,
    timeoutMs: REQUEST_TIMEOUT_MS,
    networkMessage: 'Unable to reach server. Please check your internet connection.',
    retryOnNetworkError: true,
  });

  if (!res.ok) {
    const rawDetail = parseErrorDetail(res);
    const detail = normalizeHttpErrorDetail(res.status, rawDetail, res);
    throw new ApiError(detail, res.status, classifyHttpError(res.status, detail), { retried });
  }

  return res.parsedJson as ConnectResponse;
}

export async function getOwnerStatus(token: string): Promise<OwnerStatusResponse> {
  const { res, retried } = await executeHttpRequest({
    path: '/owner/status',
    method: 'GET',
    headers: {
      Authorization: `Bearer ${token}`,
      Accept: 'application/json',
    },
    timeoutMs: REQUEST_TIMEOUT_MS,
    networkMessage: 'Network unavailable while checking approval status.',
    retryOnNetworkError: true,
  });

  if (!res.ok) {
    const rawDetail = parseErrorDetail(res);
    const detail = normalizeHttpErrorDetail(res.status, rawDetail, res);
    throw new ApiError(detail, res.status, classifyHttpError(res.status, detail), { retried });
  }

  return res.parsedJson as OwnerStatusResponse;
}

export async function logoutOwnerPhone(token: string): Promise<void> {
  try {
    await executeHttpRequest({
      path: '/owner/logout',
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'application/json',
      },
      timeoutMs: 6000,
      retryOnNetworkError: false,
    });
  } catch {
    // Best-effort logout call; local token/cache is always cleared by caller
  }
}

async function fetchOwnerWithCache<T>(
  path: string,
  cacheKey: string | null,
  token: string,
  options: { allowCacheFallback?: boolean } = {}
): Promise<FetchResult<T>> {
  const { allowCacheFallback = true } = options;

  let res: NormalizedHttpResponse;
  let retried = false;
  try {
    const result = await executeHttpRequest({
      path,
      method: 'GET',
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'application/json',
      },
      timeoutMs: REQUEST_TIMEOUT_MS,
      networkMessage: 'Offline or slow network. Please try again.',
      retryOnNetworkError: true,
    });
    res = result.res;
    retried = result.retried;
  } catch (err) {
    if (allowCacheFallback && cacheKey) {
      const cached = readEndpointCache<T>(cacheKey);
      if (cached) {
        return {
          data: cached.data,
          fromCache: true,
          cachedAt: cached.cachedAt,
        };
      }
    }
    if (err instanceof ApiError) {
      throw err;
    }
    throw new ApiError(
      'Offline or slow network. Please try again.',
      0,
      'network'
    );
  }

  if (res.status === 401 || res.status === 403) {
    clearEndpointCaches();
    const detail = parseErrorDetail(res);
    throw new ApiError(detail, res.status, classifyHttpError(res.status, detail), { retried });
  }

  if (!res.ok) {
    if (allowCacheFallback && cacheKey && res.status >= 500) {
      const cached = readEndpointCache<T>(cacheKey);
      if (cached) {
        return {
          data: cached.data,
          fromCache: true,
          cachedAt: cached.cachedAt,
        };
      }
    }
    const rawDetail = parseErrorDetail(res);
    const detail = normalizeHttpErrorDetail(res.status, rawDetail, res);
    throw new ApiError(detail, res.status, classifyHttpError(res.status, detail), { retried });
  }

  const data = res.parsedJson as T;
  if (cacheKey) {
    writeEndpointCache(cacheKey, data);
  }
  return {
    data,
    fromCache: false,
    cachedAt: null,
  };
}

export function getOwnerSummary(token: string): Promise<FetchResult<SummaryResponse>> {
  return fetchOwnerWithCache<SummaryResponse>('/owner/summary', 'summary', token);
}

export function getOwnerAlerts(token: string): Promise<FetchResult<AlertsResponse>> {
  return fetchOwnerWithCache<AlertsResponse>('/owner/alerts', 'alerts', token);
}

export const fetchAlerts = getOwnerAlerts;

export function getOwnerReports(token: string): Promise<FetchResult<ReportsResponse>> {
  return fetchOwnerWithCache<ReportsResponse>('/owner/reports', 'reports', token);
}

export const fetchReports = getOwnerReports;

export function getOwnerStock(
  token: string,
  params: { q?: string; filter?: StockFilter; limit?: number; offset?: number } = {}
): Promise<FetchResult<StockResponse>> {
  const sp = new URLSearchParams();
  if (params.q?.trim()) sp.set('q', params.q.trim());
  sp.set('filter', params.filter || 'all');
  sp.set('limit', String(params.limit ?? LIST_PAGE_SIZE));
  sp.set('offset', String(params.offset ?? 0));
  const query = sp.toString();
  const cacheKey =
    params.offset && params.offset > 0
      ? null
      : `stock_${params.filter || 'all'}_${params.q?.trim() || ''}`;
  return fetchOwnerWithCache<StockResponse>(`/owner/stock?${query}`, cacheKey, token);
}

export function getOwnerOutstanding(
  token: string,
  params: { type?: 'all' | PartyType; q?: string } = {}
): Promise<FetchResult<OutstandingResponse>> {
  const sp = new URLSearchParams();
  sp.set('type', params.type || 'all');
  if (params.q?.trim()) sp.set('q', params.q.trim());
  const query = sp.toString();
  const cacheKey = `outstanding_${params.type || 'all'}_${params.q?.trim() || ''}`;
  return fetchOwnerWithCache<OutstandingResponse>(
    `/owner/outstanding?${query}`,
    cacheKey,
    token
  );
}

export function getOwnerPartyLedger(
  token: string,
  partyType: PartyType,
  partyId: string | number
): Promise<FetchResult<PartyLedgerResponse>> {
  const encodedId = encodeURIComponent(String(partyId));
  return fetchOwnerWithCache<PartyLedgerResponse>(
    `/owner/outstanding/${partyType}/${encodedId}`,
    `ledger_${partyType}_${encodedId}`,
    token
  );
}

export function getOwnerBills(
  token: string,
  params: {
    q?: string;
    saleType?: 'all' | 'Cash' | 'Credit';
    limit?: number;
    offset?: number;
  } = {}
): Promise<FetchResult<BillsResponse>> {
  const sp = new URLSearchParams();
  if (params.q?.trim()) sp.set('q', params.q.trim());
  sp.set('sale_type', params.saleType || 'all');
  sp.set('limit', String(params.limit ?? LIST_PAGE_SIZE));
  sp.set('offset', String(params.offset ?? 0));
  const query = sp.toString();
  const cacheKey =
    params.offset && params.offset > 0
      ? null
      : `bills_${params.saleType || 'all'}_${params.q?.trim() || ''}`;
  return fetchOwnerWithCache<BillsResponse>(`/owner/bills?${query}`, cacheKey, token);
}

export function getOwnerBillDetail(
  token: string,
  billId: string | number
): Promise<FetchResult<BillDetailResponse>> {
  const encodedId = encodeURIComponent(String(billId));
  return fetchOwnerWithCache<BillDetailResponse>(
    `/owner/bills/${encodedId}`,
    `bill_${encodedId}`,
    token
  );
}

export async function postOwnerLocation(
  token: string,
  payload: {
    fix?: LocationFix | null;
    location_sharing: string;
    source?: 'connect' | 'open' | 'status';
    traits?: Partial<DeviceTraits>;
  }
): Promise<void> {
  try {
    await executeHttpRequest({
      path: '/owner/location',
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: {
        ...(payload.fix
          ? {
              lat: payload.fix.lat,
              lng: payload.fix.lng,
              ...(payload.fix.accuracy_m != null
                ? { accuracy_m: payload.fix.accuracy_m }
                : {}),
            }
          : {}),
        location_sharing: payload.location_sharing,
        source: payload.source || 'open',
        ...(payload.traits?.os_version ? { os_version: payload.traits.os_version } : {}),
        ...(payload.traits?.app_version ? { app_version: payload.traits.app_version } : {}),
        ...(payload.traits?.app_build ? { app_build: payload.traits.app_build } : {}),
        ...(payload.traits?.language ? { language: payload.traits.language } : {}),
        ...(payload.traits?.timezone ? { timezone: payload.traits.timezone } : {}),
      },
      timeoutMs: 8000,
      retryOnNetworkError: false,
    });
  } catch {
    // Non-blocking on transient network issues
  }
}

export async function logOwnerBillShare(
  token: string,
  payload: {
    bill_id: string | number;
    bill_no: string;
    amount: number;
    share_type: BillShareType;
  }
): Promise<void> {
  try {
    await executeHttpRequest({
      path: '/owner/bill-share-log',
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: {
        bill_id: String(payload.bill_id ?? ''),
        bill_no: payload.bill_no || '',
        amount: Number(payload.amount || 0),
        share_type: payload.share_type,
      },
      timeoutMs: 8000,
      retryOnNetworkError: false,
    });
  } catch {
    // Share logging must never prevent or fail PDF sharing on the owner device
  }
}

export const logBillShare = logOwnerBillShare;
