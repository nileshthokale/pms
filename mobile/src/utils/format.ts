import type { Lang } from '../types';

export interface FormatINROptions {
  synced?: boolean;
  zeroAsDash?: boolean;
  decimals?: number;
  showSign?: boolean;
}

const integerFormatter = new Intl.NumberFormat('en-IN', {
  maximumFractionDigits: 0,
});

const decimalFormatter = new Intl.NumberFormat('en-IN', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

export function formatINR(
  value: number | null | undefined,
  options: FormatINROptions = {}
): string {
  const {
    synced = true,
    zeroAsDash = false,
    decimals,
    showSign = false,
  } = options;

  if (!synced || value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }

  const num = Number(value);
  if (!Number.isFinite(num)) {
    return '—';
  }

  if (zeroAsDash && Math.abs(num) < 0.005) {
    return '—';
  }

  const abs = Math.abs(num);
  const useDecimals =
    typeof decimals === 'number'
      ? decimals > 0
      : Math.abs(abs - Math.round(abs)) >= 0.005;

  const formatted = useDecimals
    ? decimalFormatter.format(abs)
    : integerFormatter.format(Math.round(abs));

  if (num < -0.005) {
    return `-₹${formatted}`;
  }
  if (showSign && num > 0.005) {
    return `+₹${formatted}`;
  }
  return `₹${formatted}`;
}

export function formatNumberIN(
  value: number | null | undefined,
  synced = true
): string {
  if (!synced || value === null || value === undefined || Number.isNaN(value)) {
    return '—';
  }
  const num = Number(value);
  if (!Number.isFinite(num)) {
    return '—';
  }
  return integerFormatter.format(num);
}

export function formatSyncTimestamp(
  iso: string | null | undefined,
  lang: Lang
): string {
  if (!iso) {
    return lang === 'mr' ? 'अद्याप सिंक नाही' : 'Never synced';
  }
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) {
    return String(iso);
  }
  const locale = lang === 'mr' ? 'mr-IN' : 'en-IN';
  try {
    return new Intl.DateTimeFormat(locale, {
      day: '2-digit',
      month: 'short',
      hour: '2-digit',
      minute: '2-digit',
      hour12: true,
    }).format(parsed);
  } catch {
    return parsed.toLocaleString();
  }
}

export function formatClockHHMM(
  iso: string | null | undefined,
  lang: Lang = 'en'
): string | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return null;
  const locale = lang === 'mr' ? 'mr-IN' : 'en-IN';
  try {
    return new Intl.DateTimeFormat(locale, {
      hour: '2-digit',
      minute: '2-digit',
      hour12: false,
    }).format(parsed);
  } catch {
    const hh = String(parsed.getHours()).padStart(2, '0');
    const mm = String(parsed.getMinutes()).padStart(2, '0');
    return `${hh}:${mm}`;
  }
}

export function formatRelativeAge(
  iso: string | null | undefined,
  lang: Lang,
  nowMs: number = Date.now()
): string | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return null;
  const diffSec = Math.max(0, Math.floor((nowMs - parsed.getTime()) / 1000));
  if (diffSec < 5) {
    return lang === 'mr' ? 'आत्ताच' : 'just now';
  }
  if (diffSec < 60) {
    return lang === 'mr' ? `${diffSec} सेकंदांपूर्वी` : `${diffSec}s ago`;
  }
  const diffMin = Math.floor(diffSec / 60);
  if (diffMin < 60) {
    return lang === 'mr' ? `${diffMin} मिनिटांपूर्वी` : `${diffMin}m ago`;
  }
  const diffHr = Math.floor(diffMin / 60);
  if (diffHr < 24) {
    return lang === 'mr' ? `${diffHr} तासांपूर्वी` : `${diffHr}h ago`;
  }
  const diffDays = Math.floor(diffHr / 24);
  return lang === 'mr' ? `${diffDays} दिवसांपूर्वी` : `${diffDays}d ago`;
}

export function detectDeviceDefaults(): {
  deviceName: string;
  deviceModel: string;
  platform: string;
} {
  if (typeof navigator === 'undefined') {
    return {
      deviceName: 'Owner Phone',
      deviceModel: 'Mobile App',
      platform: 'web',
    };
  }

  const ua = navigator.userAgent || '';
  const isAndroid = /Android/i.test(ua);
  const isIPhone = /iPhone/i.test(ua);
  const isIPad = /iPad/i.test(ua);

  const isCapacitor =
    typeof window !== 'undefined' &&
    Boolean((window as unknown as { Capacitor?: { isNativePlatform?: () => boolean } }).Capacitor?.isNativePlatform?.());

  if (isAndroid) {
    const modelMatch = ua.match(/Android [^;]+;\s*([^)]+?)\s*(?:Build|\))/i);
    const model = modelMatch?.[1]?.trim() || 'Android Device';
    return {
      deviceName: model.length <= 40 ? model : 'Android Phone',
      deviceModel: model,
      platform: isCapacitor ? 'android' : 'android-web',
    };
  }

  if (isIPhone) {
    return {
      deviceName: "Owner's iPhone",
      deviceModel: 'iPhone',
      platform: isCapacitor ? 'ios' : 'ios-web',
    };
  }

  if (isIPad) {
    return {
      deviceName: "Owner's iPad",
      deviceModel: 'iPad',
      platform: isCapacitor ? 'ios' : 'ios-web',
    };
  }

  if (/Windows/i.test(ua)) {
    return {
      deviceName: 'Windows Browser',
      deviceModel: 'Desktop Web',
      platform: 'web',
    };
  }

  if (/Mac OS X|Macintosh/i.test(ua)) {
    return {
      deviceName: 'Mac Browser',
      deviceModel: 'Desktop Web',
      platform: 'web',
    };
  }

  return {
    deviceName: 'Owner Mobile',
    deviceModel: 'Web PWA',
    platform: 'web',
  };
}
