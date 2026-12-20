import { Capacitor } from '@capacitor/core';
import { Geolocation } from '@capacitor/geolocation';
import type { LocationFix } from '../types';

export type LocationPermissionState = 'granted' | 'prompt' | 'denied';

export interface LocationAdapter {
  isNativePlatform(): boolean;
  checkPermission(): Promise<LocationPermissionState>;
  requestPermission(): Promise<LocationPermissionState>;
  getCurrentPosition(): Promise<LocationFix>;
}

function classifyGeoError(err: unknown): 'denied' | 'gps_off' | 'timeout' {
  const code =
    typeof err === 'object' && err !== null && 'code' in err
      ? Number((err as { code?: unknown }).code)
      : NaN;
  const msg = String(
    typeof err === 'object' && err !== null && 'message' in err
      ? (err as { message?: unknown }).message
      : err || ''
  ).toLowerCase();

  if (code === 1 || msg.includes('denied') || msg.includes('permission')) {
    return 'denied';
  }
  if (
    code === 2 ||
    msg.includes('not enabled') ||
    msg.includes('disabled') ||
    msg.includes('gps') ||
    msg.includes('unavailable')
  ) {
    return 'gps_off';
  }
  return 'timeout';
}

export class LocationAccessError extends Error {
  readonly reason: 'denied' | 'gps_off' | 'timeout';

  constructor(reason: 'denied' | 'gps_off' | 'timeout', message: string) {
    super(message);
    this.name = 'LocationAccessError';
    this.reason = reason;
  }
}

export const defaultLocationAdapter: LocationAdapter = {
  isNativePlatform() {
    try {
      return Capacitor.isNativePlatform();
    } catch {
      return false;
    }
  },

  async checkPermission(): Promise<LocationPermissionState> {
    if (this.isNativePlatform()) {
      try {
        const perm = await Geolocation.checkPermissions();
        if (perm.location === 'granted' || perm.coarseLocation === 'granted') {
          return 'granted';
        }
        if (perm.location === 'denied' && perm.coarseLocation === 'denied') {
          return 'denied';
        }
        return 'prompt';
      } catch {
        return 'prompt';
      }
    }

    if (typeof navigator !== 'undefined' && navigator.permissions?.query) {
      try {
        const st = await navigator.permissions.query({
          name: 'geolocation' as PermissionName,
        });
        if (st.state === 'granted') return 'granted';
        if (st.state === 'denied') return 'denied';
        return 'prompt';
      } catch {
        return 'prompt';
      }
    }
    return 'prompt';
  },

  async requestPermission(): Promise<LocationPermissionState> {
    if (this.isNativePlatform()) {
      const perm = await Geolocation.requestPermissions({
        permissions: ['location', 'coarseLocation'],
      });
      if (perm.location === 'granted' || perm.coarseLocation === 'granted') {
        return 'granted';
      }
      if (perm.location === 'denied' && perm.coarseLocation === 'denied') {
        return 'denied';
      }
      return 'prompt';
    }

    // Web browsers trigger the native OS/browser prompt during getCurrentPosition()
    return 'prompt';
  },

  async getCurrentPosition(): Promise<LocationFix> {
    if (this.isNativePlatform()) {
      try {
        const pos = await Geolocation.getCurrentPosition({
          enableHighAccuracy: true,
          timeout: 12000,
          maximumAge: 60000,
        });
        return {
          lat: pos.coords.latitude,
          lng: pos.coords.longitude,
          accuracy_m: pos.coords.accuracy ?? null,
        };
      } catch (err) {
        const reason = classifyGeoError(err);
        if (reason !== 'timeout') {
          throw new LocationAccessError(
            reason,
            reason === 'denied'
              ? 'Location permission required for security.'
              : 'Device location / GPS is turned off.'
          );
        }
        try {
          const fallbackPos = await Geolocation.getCurrentPosition({
            enableHighAccuracy: false,
            timeout: 10000,
            maximumAge: 300000,
          });
          return {
            lat: fallbackPos.coords.latitude,
            lng: fallbackPos.coords.longitude,
            accuracy_m: fallbackPos.coords.accuracy ?? null,
          };
        } catch (err2) {
          const reason2 = classifyGeoError(err2);
          throw new LocationAccessError(
            reason2,
            reason2 === 'denied'
              ? 'Location permission required for security.'
              : 'Unable to obtain a location fix. Please ensure GPS is enabled.'
          );
        }
      }
    }

    if (typeof navigator === 'undefined' || !navigator.geolocation) {
      throw new LocationAccessError(
        'gps_off',
        'Location services are not available in this browser.'
      );
    }

    return new Promise<LocationFix>((resolve, reject) => {
      navigator.geolocation.getCurrentPosition(
        (pos) => {
          resolve({
            lat: pos.coords.latitude,
            lng: pos.coords.longitude,
            accuracy_m: pos.coords.accuracy ?? null,
          });
        },
        (err) => {
          const reason = classifyGeoError(err);
          reject(
            new LocationAccessError(
              reason,
              reason === 'denied'
                ? 'Location permission required for security.'
                : 'Location / GPS is unavailable or turned off.'
            )
          );
        },
        { enableHighAccuracy: false, timeout: 12000, maximumAge: 60000 }
      );
    });
  },
};

export type NativeLocationRequestOutcome =
  | { status: 'granted'; fix: LocationFix }
  | { status: 'denied'; permanentlyDenied: boolean }
  | { status: 'gps_off'; permanentlyDenied: false };

/**
 * Triggers the native OS location permission popup directly (no custom window).
 */
export async function requestAndCaptureForegroundLocation(
  adapter: LocationAdapter = defaultLocationAdapter
): Promise<NativeLocationRequestOutcome> {
  let initialPerm: LocationPermissionState = 'prompt';
  try {
    initialPerm = await adapter.checkPermission();
  } catch (err) {
    if (err instanceof LocationAccessError && err.reason === 'denied') {
      return { status: 'denied', permanentlyDenied: false };
    }
    return { status: 'gps_off', permanentlyDenied: false };
  }

  if (initialPerm !== 'granted') {
    let reqPerm: LocationPermissionState;
    try {
      reqPerm = await adapter.requestPermission();
    } catch (err) {
      const msg = err instanceof Error ? err.message.toLowerCase() : '';
      if (
        (err instanceof LocationAccessError && err.reason === 'denied') ||
        msg.includes('denied') ||
        msg.includes('permission')
      ) {
        return {
          status: 'denied',
          permanentlyDenied: initialPerm === 'denied',
        };
      }
      return { status: 'gps_off', permanentlyDenied: false };
    }
    if (reqPerm === 'denied' || (adapter.isNativePlatform() && reqPerm !== 'granted')) {
      return {
        status: 'denied',
        permanentlyDenied: initialPerm === 'denied',
      };
    }
  }

  try {
    const fix = await adapter.getCurrentPosition();
    return { status: 'granted', fix };
  } catch (err) {
    if (err instanceof LocationAccessError) {
      if (err.reason === 'denied') {
        return {
          status: 'denied',
          permanentlyDenied: initialPerm === 'denied',
        };
      }
      return { status: 'gps_off', permanentlyDenied: false };
    }
    return { status: 'gps_off', permanentlyDenied: false };
  }
}

export type SilentLocationOutcome =
  | { status: 'granted'; fix: LocationFix }
  | { status: 'needs_permission' }
  | { status: 'gps_off' };

/**
 * Silently reads one foreground location fix on app open if OS permission is already granted.
 * Never triggers an OS popup unless caller explicitly handles `needs_permission`.
 */
export async function captureSilentForegroundLocation(
  adapter: LocationAdapter = defaultLocationAdapter
): Promise<SilentLocationOutcome> {
  const perm = await adapter.checkPermission();
  if (perm !== 'granted') {
    return { status: 'needs_permission' };
  }
  try {
    const fix = await adapter.getCurrentPosition();
    return { status: 'granted', fix };
  } catch (err) {
    if (err instanceof LocationAccessError && err.reason === 'denied') {
      return { status: 'needs_permission' };
    }
    return { status: 'gps_off' };
  }
}
