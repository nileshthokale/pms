import { App } from '@capacitor/app';
import { Device } from '@capacitor/device';
import type { DeviceTraits } from '../types';
import { detectDeviceDefaults } from './format';

const INSTALL_ID_KEY = 'pms_owner_install_id';
const FALLBACK_APP_VERSION = '1.0.0';

function generateUuidFallback(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return crypto.randomUUID();
  }
  const bytes = new Uint8Array(16);
  if (typeof crypto !== 'undefined' && typeof crypto.getRandomValues === 'function') {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < 16; i += 1) {
      bytes[i] = Math.floor(Math.random() * 256);
    }
  }
  bytes[6] = (bytes[6] & 0x0f) | 0x40;
  bytes[8] = (bytes[8] & 0x3f) | 0x80;
  const hex = Array.from(bytes, (b) => b.toString(16).padStart(2, '0')).join('');
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`;
}

export function getOrCreateStableInstallId(
  nativeIdentifier?: string | null,
  storage: Pick<Storage, 'getItem' | 'setItem'> | null = typeof window !== 'undefined' ? window.localStorage : null
): string {
  const nativeId = (nativeIdentifier || '').trim();
  if (nativeId) {
    try {
      storage?.setItem(INSTALL_ID_KEY, nativeId);
    } catch {
      // Ignore storage error
    }
    return nativeId;
  }
  try {
    const existing = storage?.getItem(INSTALL_ID_KEY)?.trim();
    if (existing) return existing;
  } catch {
    // Ignore storage error
  }
  const fresh = `inst-${generateUuidFallback()}`;
  try {
    storage?.setItem(INSTALL_ID_KEY, fresh);
  } catch {
    // Ignore storage error
  }
  return fresh;
}

/**
 * Collect privacy-respecting device and app traits (no IMEI, serial, MAC, or SMS).
 */
export async function getDeviceTraits(): Promise<DeviceTraits> {
  const defaults = detectDeviceDefaults();
  let model = defaults.deviceModel;
  let manufacturer = '';
  let platform = defaults.platform;
  let osVersion = '';
  let deviceName = defaults.deviceName;
  let nativeId: string | null = null;
  let appVersion = FALLBACK_APP_VERSION;
  let appBuild = '1';

  try {
    const info = await Device.getInfo();
    if (info.model) model = info.model;
    if (info.manufacturer) manufacturer = info.manufacturer;
    if (info.platform) platform = info.platform;
    if (info.osVersion) osVersion = info.osVersion;
    if (info.name) {
      deviceName = info.name;
    } else if (manufacturer && model) {
      deviceName = model.toLowerCase().startsWith(manufacturer.toLowerCase())
        ? model
        : `${manufacturer} ${model}`;
    } else if (model) {
      deviceName = model;
    }
  } catch {
    // Fallback to browser defaults when running in plain PWA/test DOM
  }

  try {
    const idResult = await Device.getId();
    if (idResult?.identifier) {
      nativeId = idResult.identifier;
    }
  } catch {
    // Fallback to localStorage-persisted install ID
  }

  try {
    const appInfo = await App.getInfo();
    if (appInfo?.version) appVersion = appInfo.version;
    if (appInfo?.build) appBuild = appInfo.build;
  } catch {
    // Browser/test environment does not implement App.getInfo
  }

  const language =
    typeof navigator !== 'undefined' && navigator.language
      ? navigator.language
      : 'en';
  let timezone = '';
  try {
    timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
  } catch {
    timezone = '';
  }

  return {
    device_name: deviceName,
    device_model: model,
    manufacturer,
    platform,
    os_version: osVersion,
    app_version: appVersion,
    app_build: appBuild,
    install_id: getOrCreateStableInstallId(nativeId),
    language,
    timezone,
  };
}
