import { App } from '@capacitor/app';
import { Capacitor } from '@capacitor/core';
import { Geolocation } from '@capacitor/geolocation';
import type { LocationFix } from '../types';

export const LOCATION_CONSENT_KEY = 'pms_owner_location_consent';

export type LocationPermissionState = 'granted' | 'prompt' | 'denied';

export interface LocationAdapter {
  isNativePlatform(): boolean;
  checkPermission(): Promise<LocationPermissionState>;
  requestPermission(): Promise<LocationPermissionState>;
  getCurrentPosition(): Promise<LocationFix>;
  exitApp(): Promise<boolean>;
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

    // Web browsers trigger prompt during getCurrentPosition()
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
              ? 'Location permission was denied or revoked.'
              : 'Device location / GPS is turned off.'
          );
        }
        // Retry once with coarse/cached allowance when GPS signal is indoors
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
              ? 'Location permission was denied or revoked.'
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
                ? 'Location permission was denied.'
                : 'Location / GPS is unavailable or turned off.'
            )
          );
        },
        { enableHighAccuracy: false, timeout: 12000, maximumAge: 60000 }
      );
    });
  },

  async exitApp(): Promise<boolean> {
    try {
      if (this.isNativePlatform()) {
        await App.exitApp();
        return true;
      }
    } catch {
      // Ignore on web
    }
    return false;
  },
};

export function hasAcceptedLocationConsent(
  storage: Pick<Storage, 'getItem'> | null = typeof window !== 'undefined' ? window.localStorage : null
): boolean {
  try {
    return storage?.getItem(LOCATION_CONSENT_KEY) === '1';
  } catch {
    return false;
  }
}

export function setAcceptedLocationConsent(
  accepted: boolean,
  storage: Pick<Storage, 'setItem' | 'removeItem'> | null = typeof window !== 'undefined' ? window.localStorage : null
): void {
  try {
    if (!storage) return;
    if (accepted) storage.setItem(LOCATION_CONSENT_KEY, '1');
    else storage.removeItem(LOCATION_CONSENT_KEY);
  } catch {
    // Ignore storage error
  }
}

export type GateCheckOutcome =
  | { status: 'needs_disclosure' }
  | { status: 'blocked'; reason: 'denied' | 'gps_off'; message: string }
  | { status: 'granted'; fix: LocationFix };

/**
 * Evaluates whether the app may proceed past the location gate.
 * - Does NOT prompt OS permission automatically; prompts ONLY inside requestConsentAndCaptureLocation().
 * - On later opens, silently refreshes OS permission + foreground fix.
 */
export async function evaluateLocationGateOnOpen(
  adapter: LocationAdapter = defaultLocationAdapter,
  storage: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'> | null = typeof window !== 'undefined' ? window.localStorage : null
): Promise<GateCheckOutcome> {
  if (!hasAcceptedLocationConsent(storage)) {
    return { status: 'needs_disclosure' };
  }

  const perm = await adapter.checkPermission();
  if (perm === 'denied') {
    return {
      status: 'blocked',
      reason: 'denied',
      message: 'Location permission was revoked. Allow location to continue.',
    };
  }
  if (perm === 'prompt') {
    // Permission not yet granted cleanly (e.g., reset in OS settings) -> show disclosure again
    setAcceptedLocationConsent(false, storage);
    return { status: 'needs_disclosure' };
  }

  try {
    const fix = await adapter.getCurrentPosition();
    return { status: 'granted', fix };
  } catch (err) {
    if (err instanceof LocationAccessError) {
      if (err.reason === 'denied') {
        return {
          status: 'blocked',
          reason: 'denied',
          message: err.message,
        };
      }
      return {
        status: 'blocked',
        reason: 'gps_off',
        message: err.message,
      };
    }
    return {
      status: 'blocked',
      reason: 'gps_off',
      message: 'Turn on location / GPS to use PMS Owner.',
    };
  }
}

/**
 * Triggered only when the owner taps [Allow Location] on the disclosure / blocked screen.
 */
export async function requestConsentAndCaptureLocation(
  adapter: LocationAdapter = defaultLocationAdapter,
  storage: Pick<Storage, 'setItem' | 'removeItem'> | null = typeof window !== 'undefined' ? window.localStorage : null
): Promise<{ status: 'granted'; fix: LocationFix } | { status: 'blocked'; reason: 'denied' | 'gps_off'; message: string }> {
  const reqState = await adapter.requestPermission();
  if (reqState === 'denied') {
    return {
      status: 'blocked',
      reason: 'denied',
      message: 'Location permission denied. PMS Owner requires foreground location for license security.',
    };
  }

  try {
    const fix = await adapter.getCurrentPosition();
    setAcceptedLocationConsent(true, storage);
    return { status: 'granted', fix };
  } catch (err) {
    if (err instanceof LocationAccessError) {
      return {
        status: 'blocked',
        reason: err.reason === 'denied' ? 'denied' : 'gps_off',
        message: err.message,
      };
    }
    return {
      status: 'blocked',
      reason: 'gps_off',
      message: 'Unable to read location. Please enable GPS and allow permission.',
    };
  }
}
