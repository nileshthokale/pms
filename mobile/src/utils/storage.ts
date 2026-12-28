import type { CachedEnvelope, ConnectAttemptDiagnostics, Lang, StoredDeviceMeta } from '../types';

export interface StorageLike {
  getItem(key: string): string | null;
  setItem(key: string, value: string): void;
  removeItem(key: string): void;
  key(index: number): string | null;
  readonly length: number;
}

export const STORAGE_KEYS = {
  MOBILE_TOKEN: 'pms_owner_mobile_token',
  DEVICE_META: 'pms_owner_device_meta',
  LANG: 'pms_owner_lang',
  CACHE_PREFIX: 'pms_owner_cache_',
  CONNECT_DIAGNOSTICS: 'pms_owner_last_connect_diag',
  NOTIF_ENABLED: 'pms_owner_notif_enabled',
  NOTIF_PERM_ASKED: 'pms_owner_notif_perm_asked',
  NOTIF_BANNER_DISMISSED: 'pms_owner_notif_banner_dismissed',
} as const;

function getDefaultStorage(): StorageLike | null {
  if (typeof window === 'undefined') return null;
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

export function getStoredToken(storage: StorageLike | null = getDefaultStorage()): string | null {
  if (!storage) return null;
  try {
    const token = storage.getItem(STORAGE_KEYS.MOBILE_TOKEN);
    return token && token.trim() ? token : null;
  } catch {
    return null;
  }
}

export function setStoredSession(
  token: string,
  meta: StoredDeviceMeta,
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  storage.setItem(STORAGE_KEYS.MOBILE_TOKEN, token);
  storage.setItem(
    STORAGE_KEYS.DEVICE_META,
    JSON.stringify({
      device_id: meta.device_id,
      device_name: meta.device_name,
      shop_name: meta.shop_name,
      ...(meta.status ? { status: meta.status } : {}),
    })
  );
}

export function getStoredDeviceMeta(
  storage: StorageLike | null = getDefaultStorage()
): StoredDeviceMeta | null {
  if (!storage) return null;
  try {
    const raw = storage.getItem(STORAGE_KEYS.DEVICE_META);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredDeviceMeta>;
    if (!parsed || typeof parsed !== 'object') return null;
    const rawStatus = parsed.status;
    const status =
      rawStatus === 'pending' || rawStatus === 'approved' || rawStatus === 'revoked'
        ? rawStatus
        : undefined;
    return {
      device_id: String(parsed.device_id || ''),
      device_name: String(parsed.device_name || ''),
      shop_name: String(parsed.shop_name || ''),
      ...(status ? { status } : {}),
    };
  } catch {
    return null;
  }
}

export function updateStoredDeviceMeta(
  patch: Partial<StoredDeviceMeta>,
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  const current = getStoredDeviceMeta(storage) || {
    device_id: '',
    device_name: '',
    shop_name: '',
  };
  const nextStatus = patch.status ?? current.status;
  storage.setItem(
    STORAGE_KEYS.DEVICE_META,
    JSON.stringify({
      device_id: patch.device_id ?? current.device_id,
      device_name: patch.device_name ?? current.device_name,
      shop_name: patch.shop_name ?? current.shop_name,
      ...(nextStatus ? { status: nextStatus } : {}),
    })
  );
}

export function getStoredLang(
  storage: StorageLike | null = getDefaultStorage()
): Lang {
  if (!storage) return 'en';
  try {
    const v = storage.getItem(STORAGE_KEYS.LANG);
    return v === 'mr' ? 'mr' : 'en';
  } catch {
    return 'en';
  }
}

export function setStoredLang(
  lang: Lang,
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  try {
    storage.setItem(STORAGE_KEYS.LANG, lang);
  } catch {
    // Ignore storage quota errors
  }
}

export function writeEndpointCache<T>(
  cacheKey: string,
  data: T,
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  const envelope: CachedEnvelope<T> = {
    cachedAt: new Date().toISOString(),
    data,
  };
  try {
    storage.setItem(`${STORAGE_KEYS.CACHE_PREFIX}${cacheKey}`, JSON.stringify(envelope));
  } catch {
    // Ignore storage quota errors for large responses
  }
}

export function readEndpointCache<T>(
  cacheKey: string,
  storage: StorageLike | null = getDefaultStorage()
): CachedEnvelope<T> | null {
  if (!storage) return null;
  try {
    const raw = storage.getItem(`${STORAGE_KEYS.CACHE_PREFIX}${cacheKey}`);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as CachedEnvelope<T>;
    if (!parsed || typeof parsed !== 'object' || !('data' in parsed)) {
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

export function clearEndpointCaches(
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  const keysToDelete: string[] = [];
  for (let i = 0; i < storage.length; i += 1) {
    const k = storage.key(i);
    if (k && k.startsWith(STORAGE_KEYS.CACHE_PREFIX)) {
      keysToDelete.push(k);
    }
  }
  keysToDelete.forEach((k) => storage.removeItem(k));
}

export function clearAuthAndCache(
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  storage.removeItem(STORAGE_KEYS.MOBILE_TOKEN);
  storage.removeItem(STORAGE_KEYS.DEVICE_META);
  clearEndpointCaches(storage);

  if (typeof navigator !== 'undefined' && navigator.serviceWorker?.controller) {
    try {
      navigator.serviceWorker.controller.postMessage({ type: 'CLEAR_OWNER_CACHE' });
    } catch {
      // Best-effort SW cache purge
    }
  }
}

export function writeConnectDiagnostics(
  diag: ConnectAttemptDiagnostics,
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  try {
    storage.setItem(STORAGE_KEYS.CONNECT_DIAGNOSTICS, JSON.stringify(diag));
  } catch {
    // Ignore storage quota / private mode issues
  }
}

export function getStoredNotificationEnabled(
  storage: StorageLike | null = getDefaultStorage()
): boolean {
  if (!storage) return false;
  try {
    return storage.getItem(STORAGE_KEYS.NOTIF_ENABLED) === '1';
  } catch {
    return false;
  }
}

export function setStoredNotificationEnabled(
  enabled: boolean,
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  try {
    storage.setItem(STORAGE_KEYS.NOTIF_ENABLED, enabled ? '1' : '0');
  } catch {
    // Ignore storage errors
  }
}

export function getStoredNotificationPermissionAsked(
  storage: StorageLike | null = getDefaultStorage()
): boolean {
  if (!storage) return false;
  try {
    return storage.getItem(STORAGE_KEYS.NOTIF_PERM_ASKED) === '1';
  } catch {
    return false;
  }
}

export function setStoredNotificationPermissionAsked(
  asked: boolean,
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  try {
    storage.setItem(STORAGE_KEYS.NOTIF_PERM_ASKED, asked ? '1' : '0');
  } catch {
    // Ignore storage errors
  }
}

export function getStoredNotificationBannerDismissed(
  storage: StorageLike | null = getDefaultStorage()
): boolean {
  if (!storage) return false;
  try {
    return storage.getItem(STORAGE_KEYS.NOTIF_BANNER_DISMISSED) === '1';
  } catch {
    return false;
  }
}

export function setStoredNotificationBannerDismissed(
  dismissed: boolean,
  storage: StorageLike | null = getDefaultStorage()
): void {
  if (!storage) return;
  try {
    storage.setItem(STORAGE_KEYS.NOTIF_BANNER_DISMISSED, dismissed ? '1' : '0');
  } catch {
    // Ignore storage errors
  }
}

export function readConnectDiagnostics(
  storage: StorageLike | null = getDefaultStorage()
): ConnectAttemptDiagnostics | null {
  if (!storage) return null;
  try {
    const raw = storage.getItem(STORAGE_KEYS.CONNECT_DIAGNOSTICS);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<ConnectAttemptDiagnostics>;
    if (!parsed || typeof parsed !== 'object' || !parsed.timestamp) {
      return null;
    }
    return {
      timestamp: String(parsed.timestamp),
      apiBaseHost: String(parsed.apiBaseHost || ''),
      transport: parsed.transport === 'native_http' ? 'native_http' : 'web_fetch',
      stepReached:
        parsed.stepReached === 'location' ||
        parsed.stepReached === 'traits' ||
        parsed.stepReached === 'request' ||
        parsed.stepReached === 'response'
          ? parsed.stepReached
          : 'request',
      httpStatus: typeof parsed.httpStatus === 'number' ? parsed.httpStatus : null,
      errorType: parsed.errorType ? String(parsed.errorType) : null,
      errorCode: parsed.errorCode ? String(parsed.errorCode) : null,
      errorMessage: parsed.errorMessage ? String(parsed.errorMessage) : null,
      serverReachable: typeof parsed.serverReachable === 'boolean' ? parsed.serverReachable : null,
      pingStatus: typeof parsed.pingStatus === 'number' ? parsed.pingStatus : null,
      pingError: parsed.pingError ? String(parsed.pingError) : null,
      retried: Boolean(parsed.retried),
      oemRestrictionHint: Boolean(parsed.oemRestrictionHint),
    };
  } catch {
    return null;
  }
}
