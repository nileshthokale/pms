import { API_BASE, LIST_PAGE_SIZE } from '../config';
import type {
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

  constructor(message: string, status: number, kind: ApiErrorKind) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.kind = kind;
  }
}

export interface FetchResult<T> {
  data: T;
  fromCache: boolean;
  cachedAt: string | null;
}

export const REQUEST_TIMEOUT_MS = 15000;

export function formatHttpErrorMessage(err: ApiError): string {
  if (err.status === 429) {
    return err.message;
  }
  if (err.status > 0 && !err.message.includes(String(err.status))) {
    return `${err.message} (HTTP ${err.status})`;
  }
  return err.message;
}

async function fetchWithTimeout(
  input: RequestInfo | URL,
  init: RequestInit = {},
  timeoutMs: number = REQUEST_TIMEOUT_MS,
  networkMessage = 'Unable to reach server. Please check your internet connection.'
): Promise<Response> {
  const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
  let timedOut = false;
  const timer = controller
    ? globalThis.setTimeout(() => {
        timedOut = true;
        controller.abort();
      }, timeoutMs)
    : null;

  try {
    return await fetch(input, {
      ...init,
      ...(controller && !init.signal ? { signal: controller.signal } : {}),
    });
  } catch (err) {
    if (timedOut || (err instanceof DOMException && err.name === 'AbortError')) {
      throw new ApiError(
        'Request timed out. Please check your internet connection and retry.',
        0,
        'network'
      );
    }
    const rawMsg = err instanceof Error && err.message ? err.message.trim() : '';
    const isGenericFetch =
      !rawMsg ||
      rawMsg.toLowerCase().includes('failed to fetch') ||
      rawMsg.toLowerCase().includes('networkerror') ||
      rawMsg.toLowerCase().includes('load failed');
    throw new ApiError(
      isGenericFetch ? networkMessage : `${networkMessage} (${rawMsg})`,
      0,
      'network'
    );
  } finally {
    if (timer !== null) {
      globalThis.clearTimeout(timer);
    }
  }
}

function retryWaitMessageFromHeaders(res: Response): string {
  const retryHeader = res.headers?.get?.('Retry-After');
  const retrySeconds = retryHeader ? Number.parseInt(retryHeader, 10) : Number.NaN;
  const waitMins =
    Number.isFinite(retrySeconds) && retrySeconds > 0
      ? Math.max(1, Math.ceil(retrySeconds / 60))
      : 15;
  return `Too many attempts. Wait ${waitMins} ${waitMins === 1 ? 'minute' : 'minutes'}.`;
}

async function parseErrorDetail(res: Response): Promise<string> {
  try {
    const body = (await res.json()) as {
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
  } catch {
    // Non-JSON error body
  }
  if (res.status === 429) {
    return retryWaitMessageFromHeaders(res);
  }
  return res.statusText || `HTTP ${res.status}`;
}

function normalizeHttpErrorDetail(status: number, detail: string, res: Response): string {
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

export async function connectOwnerPhone(
  payload: ConnectPayload
): Promise<ConnectResponse> {
  const res = await fetchWithTimeout(
    `${API_BASE}/owner/connect`,
    {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify(payload),
    },
    REQUEST_TIMEOUT_MS,
    'Unable to reach server. Please check your internet connection.'
  );

  if (!res.ok) {
    const rawDetail = await parseErrorDetail(res);
    const detail = normalizeHttpErrorDetail(res.status, rawDetail, res);
    throw new ApiError(detail, res.status, classifyHttpError(res.status, detail));
  }

  return (await res.json()) as ConnectResponse;
}

export async function getOwnerStatus(token: string): Promise<OwnerStatusResponse> {
  const res = await fetchWithTimeout(
    `${API_BASE}/owner/status`,
    {
      method: 'GET',
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'application/json',
      },
    },
    REQUEST_TIMEOUT_MS,
    'Network unavailable while checking approval status.'
  );

  if (!res.ok) {
    const rawDetail = await parseErrorDetail(res);
    const detail = normalizeHttpErrorDetail(res.status, rawDetail, res);
    throw new ApiError(detail, res.status, classifyHttpError(res.status, detail));
  }

  return (await res.json()) as OwnerStatusResponse;
}

export async function logoutOwnerPhone(token: string): Promise<void> {
  try {
    await fetchWithTimeout(`${API_BASE}/owner/logout`, {
      method: 'POST',
      headers: {
        Authorization: `Bearer ${token}`,
        Accept: 'application/json',
      },
    }, 6000);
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

  let res: Response;
  try {
    res = await fetchWithTimeout(
      `${API_BASE}${path}`,
      {
        method: 'GET',
        headers: {
          Authorization: `Bearer ${token}`,
          Accept: 'application/json',
        },
      },
      REQUEST_TIMEOUT_MS,
      'Offline or slow network. Please try again.'
    );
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
    const detail = await parseErrorDetail(res);
    throw new ApiError(detail, res.status, classifyHttpError(res.status, detail));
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
    const rawDetail = await parseErrorDetail(res);
    const detail = normalizeHttpErrorDetail(res.status, rawDetail, res);
    throw new ApiError(detail, res.status, classifyHttpError(res.status, detail));
  }

  const data = (await res.json()) as T;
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
    await fetchWithTimeout(
      `${API_BASE}/owner/location`,
      {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
          Accept: 'application/json',
        },
        body: JSON.stringify({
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
        }),
      },
      8000
    );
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
    await fetchWithTimeout(
      `${API_BASE}/owner/bill-share-log`,
      {
        method: 'POST',
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/json',
          Accept: 'application/json',
        },
        body: JSON.stringify({
          bill_id: String(payload.bill_id ?? ''),
          bill_no: payload.bill_no || '',
          amount: Number(payload.amount || 0),
          share_type: payload.share_type,
        }),
      },
      8000
    );
  } catch {
    // Share logging must never prevent or fail PDF sharing on the owner device
  }
}
