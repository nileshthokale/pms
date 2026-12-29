import { Capacitor } from '@capacitor/core';
import { LocalNotifications } from '@capacitor/local-notifications';
import type { AlertsPayload, Lang } from '../types';
import { formatINR } from './format';
import {
  type StorageLike,
  getStoredNotificationEnabled,
  getStoredNotificationPermissionAsked,
  setStoredNotificationEnabled,
  setStoredNotificationPermissionAsked,
} from './storage';

export const DAILY_ALERT_NOTIFICATION_ID = 9001;

export type NotificationPermState = 'granted' | 'denied' | 'prompt';

export interface NotificationAdapter {
  isNativePlatform(): boolean;
  checkPermission(): Promise<NotificationPermState>;
  requestPermission(): Promise<NotificationPermState>;
  scheduleDaily(params: {
    id: number;
    title: string;
    body: string;
    hour: number;
    minute: number;
  }): Promise<void>;
  cancel(id: number): Promise<void>;
  addActionListener(cb: () => void): Promise<() => Promise<void>>;
}

function normalizePerm(raw: string | undefined | null): NotificationPermState {
  if (raw === 'granted') return 'granted';
  if (raw === 'denied') return 'denied';
  return 'prompt';
}

export const defaultNotificationAdapter: NotificationAdapter = {
  isNativePlatform() {
    try {
      return Capacitor.isNativePlatform();
    } catch {
      return false;
    }
  },
  async checkPermission() {
    try {
      const res = await LocalNotifications.checkPermissions();
      return normalizePerm(res?.display);
    } catch {
      return 'denied';
    }
  },
  async requestPermission() {
    try {
      const res = await LocalNotifications.requestPermissions();
      return normalizePerm(res?.display);
    } catch {
      return 'denied';
    }
  },
  async scheduleDaily({ id, title, body, hour, minute }) {
    try {
      await LocalNotifications.cancel({ notifications: [{ id }] });
    } catch {
      // Ignore if not previously scheduled
    }
    await LocalNotifications.schedule({
      notifications: [
        {
          id,
          title,
          body,
          schedule: {
            on: { hour, minute },
            repeats: true,
            allowWhileIdle: true,
          },
          extra: { targetTab: 'alerts' },
        },
      ],
    });
  },
  async cancel(id) {
    try {
      await LocalNotifications.cancel({ notifications: [{ id }] });
    } catch {
      // Ignore cancel failures
    }
  },
  async addActionListener(cb) {
    const handle = await LocalNotifications.addListener(
      'localNotificationActionPerformed',
      () => cb()
    );
    return () => handle.remove();
  },
};

export function buildDailyAlertNotificationTitle(
  shopName: string | null | undefined,
  lang: Lang
): string {
  const shop = String(shopName || '').trim();
  if (lang === 'mr') {
    return shop ? `${shop} — साठा व मुदत सूचना` : 'साठा व मुदत सूचना';
  }
  return shop ? `${shop} — Daily Alerts` : 'Daily Alerts';
}

export function buildDailyAlertNotificationBody(
  alerts: AlertsPayload | null | undefined,
  lang: Lang
): string {
  if (!alerts) {
    return lang === 'mr'
      ? 'अद्याप सिंक केलेली सूचना माहिती नाही — सिंक करण्यासाठी PMS Owner उघडा.'
      : 'No synced alert data yet — open PMS Owner to sync.';
  }

  const exp30 = Math.max(0, Number(alerts.counts?.expiring_30 ?? alerts.expiring_30?.length ?? 0));
  const exp30Value = Number(alerts.values?.expiring_30_mrp ?? 0);
  const lowStock = Math.max(0, Number(alerts.counts?.low_stock ?? alerts.low_stock?.length ?? 0));
  const dlCount = Math.max(
    0,
    Number(alerts.drug_licence_counts?.total ?? alerts.drug_licence_alerts?.length ?? 0)
  );
  const valueText = formatINR(exp30Value, { synced: true });

  if (lang === 'mr') {
    const base = `३० दिवसांत मुदत संपणाऱ्या ${exp30} बॅचेस (${valueText}), ${lowStock} औषधे कमी साठा`;
    return dlCount > 0 ? `${base}, ${dlCount} ड्रग लायसन्स सूचना` : base;
  }
  const base = `${exp30} batches expiring in 30 days (${valueText}), ${lowStock} items low stock`;
  return dlCount > 0 ? `${base}, ${dlCount} drug licence alerts` : base;
}

export interface NotificationActionOutcome {
  ok: boolean;
  status: 'scheduled' | 'disabled' | 'denied' | 'unsupported' | 'already_denied';
}

export async function enableDailyAlertNotification(params: {
  alerts: AlertsPayload | null | undefined;
  shopName?: string | null;
  lang: Lang;
  adapter?: NotificationAdapter;
  storage?: StorageLike | null;
  userInitiated?: boolean;
}): Promise<NotificationActionOutcome> {
  const {
    alerts,
    shopName,
    lang,
    adapter = defaultNotificationAdapter,
    storage,
    userInitiated = true,
  } = params;

  if (!adapter.isNativePlatform()) {
    // Graceful no-op on web/PWA — still persist user toggle preference cleanly
    if (userInitiated) {
      setStoredNotificationEnabled(true, storage);
    }
    return { ok: false, status: 'unsupported' };
  }

  let perm = await adapter.checkPermission();
  if (perm === 'prompt') {
    const alreadyAsked = getStoredNotificationPermissionAsked(storage);
    if (!alreadyAsked || userInitiated) {
      setStoredNotificationPermissionAsked(true, storage);
      perm = await adapter.requestPermission();
    }
  } else if (perm === 'denied') {
    setStoredNotificationEnabled(false, storage);
    return { ok: false, status: 'already_denied' };
  }

  if (perm !== 'granted') {
    setStoredNotificationEnabled(false, storage);
    return { ok: false, status: 'denied' };
  }

  try {
    await adapter.scheduleDaily({
      id: DAILY_ALERT_NOTIFICATION_ID,
      title: buildDailyAlertNotificationTitle(shopName, lang),
      body: buildDailyAlertNotificationBody(alerts, lang),
      hour: 9,
      minute: 0,
    });
    setStoredNotificationEnabled(true, storage);
    return { ok: true, status: 'scheduled' };
  } catch {
    return { ok: false, status: 'unsupported' };
  }
}

export async function disableDailyAlertNotification(
  adapter: NotificationAdapter = defaultNotificationAdapter,
  storage?: StorageLike | null
): Promise<NotificationActionOutcome> {
  setStoredNotificationEnabled(false, storage);
  if (!adapter.isNativePlatform()) {
    return { ok: true, status: 'disabled' };
  }
  await adapter.cancel(DAILY_ALERT_NOTIFICATION_ID);
  return { ok: true, status: 'disabled' };
}

export async function refreshDailyAlertNotificationIfEnabled(params: {
  alerts: AlertsPayload | null | undefined;
  shopName?: string | null;
  lang: Lang;
  adapter?: NotificationAdapter;
  storage?: StorageLike | null;
}): Promise<NotificationActionOutcome> {
  const { alerts, shopName, lang, adapter = defaultNotificationAdapter, storage } = params;
  if (!getStoredNotificationEnabled(storage)) {
    return { ok: true, status: 'disabled' };
  }
  if (!adapter.isNativePlatform()) {
    return { ok: false, status: 'unsupported' };
  }
  const perm = await adapter.checkPermission();
  if (perm !== 'granted') {
    return { ok: false, status: 'denied' };
  }
  try {
    await adapter.scheduleDaily({
      id: DAILY_ALERT_NOTIFICATION_ID,
      title: buildDailyAlertNotificationTitle(shopName, lang),
      body: buildDailyAlertNotificationBody(alerts, lang),
      hour: 9,
      minute: 0,
    });
    return { ok: true, status: 'scheduled' };
  } catch {
    return { ok: false, status: 'unsupported' };
  }
}

export async function registerNotificationTapListener(
  onOpenAlerts: () => void,
  adapter: NotificationAdapter = defaultNotificationAdapter
): Promise<(() => Promise<void>) | null> {
  if (!adapter.isNativePlatform()) return null;
  try {
    return await adapter.addActionListener(onOpenAlerts);
  } catch {
    return null;
  }
}
