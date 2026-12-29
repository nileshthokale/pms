import { describe, expect, it, vi } from 'vitest';
import { existsSync } from 'node:fs';
import { resolve } from 'node:path';
import { inflateSync } from 'node:zlib';
import { Capacitor } from '@capacitor/core';
import { API_BASE, AUTO_REFRESH_INTERVAL_MS, LIST_PAGE_SIZE, STATUS_POLL_INTERVAL_MS } from '../config';
import {
  amountToIndianWords,
  formatAmountIN2,
  formatBillExpiry,
  generateBillPdf,
  sanitizeBillFileName,
} from '../utils/billPdf';
import { TRANSLATIONS, t } from '../i18n/translations';
import { detectDeviceDefaults, formatClockHHMM, formatINR, formatNumberIN, formatRelativeAge } from '../utils/format';
import { getOrCreateStableInstallId } from '../utils/deviceInfo';
import type { ConnectPayload, ConnectResponse } from '../types';
import {
  type LocationAdapter,
  captureSilentForegroundLocation,
  requestAndCaptureForegroundLocation,
} from '../utils/location';
import { connectWithNativePermission } from '../screens/LoginScreen';
import { buildBillWhatsAppText, buildExpiryShareText, buildUdhariReminderText, buildUdhariWhatsAppUrl, buildWhatsAppShareUrl, normalizeWhatsAppPhone } from '../utils/whatsapp';
import { getAlertFilterRows, getDrugLicenceAlerts, getTotalAlertCount } from '../screens/AlertsScreen';
import {
  DAILY_ALERT_NOTIFICATION_ID,
  type NotificationAdapter,
  buildDailyAlertNotificationBody,
  buildDailyAlertNotificationTitle,
  disableDailyAlertNotification,
  enableDailyAlertNotification,
} from '../utils/notifications';
import {
  buildGstSummaryShareText,
  computeGstNetPayable,
  computeMonthPctChange,
  formatPctChange,
  getUnrecordedGstCounts,
} from '../utils/reports';
import { generateGstSummaryPdf, sanitizeGstFileName } from '../utils/gstPdf';
import {
  clearAuthAndCache,
  getStoredDeviceMeta,
  getStoredLang,
  getStoredToken,
  readConnectDiagnostics,
  readEndpointCache,
  setStoredLang,
  setStoredSession,
  updateStoredDeviceMeta,
  type StorageLike,
  writeEndpointCache,
} from '../utils/storage';
import {
  ApiError,
  NETWORK_RETRY_DELAY_MS,
  connectOwnerPhone,
  fetchAlerts,
  fetchReports,
  formatHttpErrorMessage,
  getOwnerBills,
  getOwnerStatus,
  getOwnerStock,
  getOwnerSummary,
  logBillShare,
  logOwnerBillShare,
  pingOwnerServer,
  setNativeHttpInvokerForTests,
  setNetworkRetryDelayForTests,
} from '../services/api';

class MemoryStorage implements StorageLike {
  private map = new Map<string, string>();

  get length(): number {
    return this.map.size;
  }

  key(index: number): string | null {
    return Array.from(this.map.keys())[index] ?? null;
  }

  getItem(key: string): string | null {
    return this.map.get(key) ?? null;
  }

  setItem(key: string, value: string): void {
    this.map.set(key, value);
  }

  removeItem(key: string): void {
    this.map.delete(key);
  }

  keys(): string[] {
    return Array.from(this.map.keys());
  }

  dumpAllValues(): string {
    return Array.from(this.map.values()).join('\n');
  }
}

describe('INR formatter', () => {
  it('formats Indian numbers with ₹ and commas', () => {
    expect(formatINR(123456)).toBe('₹1,23,456');
    expect(formatINR(1234567)).toBe('₹12,34,567');
    expect(formatINR(1234.5)).toBe('₹1,234.50');
    expect(formatINR(-450)).toBe('-₹450');
  });

  it('returns — when unsynced or null/undefined/NaN', () => {
    expect(formatINR(0, { synced: false })).toBe('—');
    expect(formatINR(500, { synced: false })).toBe('—');
    expect(formatINR(null)).toBe('—');
    expect(formatINR(undefined)).toBe('—');
    expect(formatINR(Number.NaN)).toBe('—');
    expect(formatINR(0, { zeroAsDash: true })).toBe('—');
    expect(formatINR(0, { synced: true })).toBe('₹0');
    expect(formatNumberIN(12500, true)).toBe('12,500');
    expect(formatNumberIN(12500, false)).toBe('—');
  });
});

describe('Bilingual EN / Marathi translations', () => {
  it('has full parity between en and mr translation keys', () => {
    const enKeys = Object.keys(TRANSLATIONS.en).sort();
    const mrKeys = Object.keys(TRANSLATIONS.mr).sort();
    expect(mrKeys).toEqual(enKeys);
    for (const key of enKeys) {
      const k = key as keyof typeof TRANSLATIONS.en;
      expect(t('en')[k].trim().length).toBeGreaterThan(0);
      expect(t('mr')[k].trim().length).toBeGreaterThan(0);
    }
  });
});

describe('WhatsApp bill share builder', () => {
  it('formats itemized receipt and encodes wa.me URL cleanly', () => {
    const text = buildBillWhatsAppText(
      {
        id: 101,
        bill_no: 'CS-204',
        sale_date: '2026-12-19',
        sale_time: '17:30',
        sale_type: 'Cash',
        patient_name: 'Ramesh Patil',
        total_amount: 550,
        discount: 50,
        round_off: 0,
        net_amount: 500,
        items: [
          { item_name: 'Dolo 650', batch_no: 'DL12', qty: 2, mrp: 35, amount: 70 },
          { item_name: 'Augmentin 625', qty: 1, mrp: 480, amount: 480 },
        ],
      },
      { name: 'Shree Sai Medical', phone: '9876543210' }
    );

    expect(text).toContain('*Shree Sai Medical*');
    expect(text).toContain('Bill No: *CS-204*');
    expect(text).toContain('Ramesh Patil');
    expect(text).toContain('Dolo 650 [B:DL12] x 2 = ₹70');
    expect(text).toContain('*Net Amount: ₹500*');

    const url = buildWhatsAppShareUrl(text);
    expect(url.startsWith('https://wa.me/?text=')).toBe(true);
    expect(decodeURIComponent(url.replace('https://wa.me/?text=', ''))).toBe(text);
  });
});

describe('Session storage & no-license-key security', () => {
  it('never stores license key and clears token + endpoint caches on logout', () => {
    const store = new MemoryStorage();
    setStoredLang('mr', store);
    setStoredSession(
      'tok_mobile_secret_123',
      {
        device_id: 'dev-1',
        device_name: 'Owner Phone',
        shop_name: 'Shree Medical',
      },
      store
    );
    writeEndpointCache('summary', { has_snapshot: true }, store);
    writeEndpointCache('bills_all_', { has_snapshot: true, bills: [] }, store);

    expect(getStoredToken(store)).toBe('tok_mobile_secret_123');
    expect(readEndpointCache('summary', store)).not.toBeNull();
    expect(store.dumpAllValues().toLowerCase()).not.toContain('license_key');

    clearAuthAndCache(store);

    expect(getStoredToken(store)).toBeNull();
    expect(readEndpointCache('summary', store)).toBeNull();
    expect(readEndpointCache('bills_all_', store)).toBeNull();
    // Language preference survives logout
    expect(getStoredLang(store)).toBe('mr');
  });
});

describe('API config & revocation cache wiping', () => {
  it('uses single default API_BASE without trailing slash and sensible device defaults', () => {
    expect(API_BASE).toBe('https://pms-zeta-livid.vercel.app');
    const defaults = detectDeviceDefaults();
    expect(defaults.deviceName.length).toBeGreaterThan(0);
    expect(defaults.platform.length).toBeGreaterThan(0);
  });

  it('caches 200 summary, falls back on network failure, and wipes cache on 403 revoked', async () => {
    const store = new MemoryStorage();
    const originalWindow = (globalThis as { window?: unknown }).window;
    const originalFetch = globalThis.fetch;

    (globalThis as { window?: unknown }).window = { localStorage: store };

    try {
      // 1. Live 200 response caches summary
      globalThis.fetch = async () =>
        new Response(
          JSON.stringify({
            has_snapshot: true,
            last_synced_at: '2026-12-19T11:30:00Z',
            summary: { today_sales: 12345 },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );

      const live = await getOwnerSummary('tok_123');
      expect(live.fromCache).toBe(false);
      expect(live.data.summary?.today_sales).toBe(12345);
      expect(readEndpointCache('summary', store)).not.toBeNull();

      // 2. Offline / network error serves cached summary
      globalThis.fetch = async () => {
        throw new TypeError('Failed to fetch');
      };
      const cached = await getOwnerSummary('tok_123');
      expect(cached.fromCache).toBe(true);
      expect(cached.data.summary?.today_sales).toBe(12345);

      // 3. 403 revoked clears cached data and throws ApiError instead of serving stale cache
      globalThis.fetch = async () =>
        new Response(JSON.stringify({ detail: 'Device revoked' }), {
          status: 403,
          headers: { 'Content-Type': 'application/json' },
        });

      await expect(getOwnerSummary('tok_123')).rejects.toBeInstanceOf(ApiError);
      expect(readEndpointCache('summary', store)).toBeNull();
    } finally {
      globalThis.fetch = originalFetch;
      (globalThis as { window?: unknown }).window = originalWindow;
    }
  });

  it('persists approved status for instant cached boot and keeps pagination cache clean', async () => {
    expect(STATUS_POLL_INTERVAL_MS).toBe(2000);
    expect(AUTO_REFRESH_INTERVAL_MS).toBe(5000);
    expect(LIST_PAGE_SIZE).toBe(50);

    const store = new MemoryStorage();
    setStoredSession(
      'tok_approved_1',
      {
        device_id: 'dev-approved',
        device_name: 'Owner Phone',
        shop_name: 'Shree Medical',
        status: 'approved',
      },
      store
    );
    expect(getStoredDeviceMeta(store)?.status).toBe('approved');
    updateStoredDeviceMeta({ status: 'revoked' }, store);
    expect(getStoredDeviceMeta(store)?.status).toBe('revoked');

    const originalWindow = (globalThis as { window?: unknown }).window;
    const originalFetch = globalThis.fetch;
    (globalThis as { window?: unknown }).window = { localStorage: store };
    const requestedUrls: string[] = [];

    try {
      globalThis.fetch = async (input: RequestInfo | URL) => {
        const url = String(input);
        requestedUrls.push(url);
        if (url.includes('/owner/stock')) {
          return new Response(
            JSON.stringify({
              has_snapshot: true,
              total: 120,
              counts: { all: 120 },
              items: [{ item_name: url.includes('offset=50') ? 'Page2Med' : 'Page1Med', qty: 10 }],
            }),
            { status: 200, headers: { 'Content-Type': 'application/json' } }
          );
        }
        return new Response(
          JSON.stringify({
            has_snapshot: true,
            total: 90,
            bills: [{ id: 1, bill_no: url.includes('offset=50') ? 'B-051' : 'B-001', total_amount: 100 }],
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      };

      const page1 = await getOwnerStock('tok_approved_1');
      expect(page1.data.items[0].item_name).toBe('Page1Med');
      expect(requestedUrls[0]).toContain('limit=50');
      expect(requestedUrls[0]).toContain('offset=0');

      const page2 = await getOwnerStock('tok_approved_1', { offset: 50 });
      expect(page2.data.items[0].item_name).toBe('Page2Med');
      // Page 2 must not overwrite the cached page 0 list
      expect(readEndpointCache<{ items: Array<{ item_name: string }> }>('stock_all_', store)?.data.items[0].item_name).toBe('Page1Med');

      const bills1 = await getOwnerBills('tok_approved_1');
      expect(bills1.data.bills[0].bill_no).toBe('B-001');
      expect(requestedUrls[2]).toContain('limit=50');
    } finally {
      globalThis.fetch = originalFetch;
      (globalThis as { window?: unknown }).window = originalWindow;
    }
  });
});

function extractPdfTextStreams(pdfBytes: Uint8Array): string {
  const buf = Buffer.from(pdfBytes);
  const latin = buf.toString('latin1');
  const chunks: string[] = [latin];
  const marker = /stream\r?\n/g;
  let match: RegExpExecArray | null;
  while ((match = marker.exec(latin)) !== null) {
    const start = match.index + match[0].length;
    const end = latin.indexOf('endstream', start);
    if (end === -1) break;
    let slice = buf.subarray(start, end);
    while (slice.length > 0 && (slice[slice.length - 1] === 0x0a || slice[slice.length - 1] === 0x0d)) {
      slice = slice.subarray(0, slice.length - 1);
    }
    try {
      chunks.push(inflateSync(slice).toString('latin1'));
    } catch {
      // Non-FlateDecode or raw stream; ignore
    }
  }
  return chunks.join('\n');
}

describe('A5 Bill PDF generation', () => {
  it('formats Indian words, expiry, and Bill-<bill_no>.pdf filename safely', () => {
    expect(sanitizeBillFileName('2026-2027/042')).toBe('Bill-2026-2027-042.pdf');
    expect(sanitizeBillFileName('CS 204')).toBe('Bill-CS-204.pdf');
    expect(formatAmountIN2(123456)).toBe('1,23,456.00');
    expect(formatBillExpiry('2027-05-01')).toBe('01/05/2027');
    expect(formatBillExpiry('12/27')).toBe('12/2027');
    expect(amountToIndianWords(0)).toBe('Rupees Zero Only');
    expect(amountToIndianWords(123456)).toBe(
      'Rupees One Lakh Twenty Three Thousand Four Hundred Fifty Six Only'
    );
    expect(amountToIndianWords(123456.5)).toBe(
      'Rupees One Lakh Twenty Three Thousand Four Hundred Fifty Six and Fifty Paise Only'
    );
  });

  it('generates valid A5 PDF containing bill no, grand total, GST breakup, and optional rate', async () => {
    const pdf = await generateBillPdf(
      {
        id: 1,
        bill_no: '2026-2027-042',
        sale_date: '2026-12-20',
        sale_time: '09:45 AM',
        sale_type: 'Cash',
        patient_name: 'Ramesh Patil',
        customer_phone: '9876543210',
        doctor_name: 'Dr. Deshmukh',
        total_amount: 124000,
        discount: 544,
        round_off: 0,
        net_amount: 123456,
        paid_amount: 123456,
        gst_breakup: [
          { gst_rate: 12, taxable_amount: 110228.57, cgst_amount: 6613.71, sgst_amount: 6613.72 },
        ],
        items: [
          {
            item_name: 'Augmentin 625 Duo Tablet',
            batch_no: 'AG901',
            expiry: '11/27',
            qty: 100,
            mrp: 223.5,
            rate: 195.0,
            amount: 19500,
          },
          {
            item_name: 'Human Insulin Penfill',
            batch_no: 'IN440',
            expiry: '2027-08-31',
            qty: 120,
            mrp: 900.0,
            rate: 870.83,
            amount: 104500,
          },
        ],
      },
      {
        name: 'SHREE SAMARTH MEDICAL AND GEN STORE',
        address: 'GHORPADE HOSPITAL, RAHURI',
        jurisdiction: 'AHMEDNAGAR',
        phone: '9822001122',
        gstin: '27ABCDE1234F1Z5',
        licence: '20-MH-AHM-61069,21-MH-AHM-61070',
      }
    );

    expect(pdf.fileName).toBe('Bill-2026-2027-042.pdf');
    expect(pdf.pageCount).toBe(1);
    expect(pdf.hasRateColumn).toBe(true);
    expect(pdf.hasGstBreakup).toBe(true);
    expect(pdf.hasOverlap).toBe(false);
    expect(pdf.bytes.length).toBeGreaterThan(1500);

    const header = Buffer.from(pdf.bytes.subarray(0, 5)).toString('ascii');
    const tail = Buffer.from(pdf.bytes.subarray(pdf.bytes.length - 10)).toString('ascii');
    expect(header).toBe('%PDF-');
    expect(tail).toContain('%%EOF');

    const text = extractPdfTextStreams(pdf.bytes);
    expect(text).toContain('2026-2027-042');
    expect(text).toContain('1,23,456.00');
    expect(text).toContain('SHREE SAMARTH MEDICAL AND GEN STORE');
    expect(text).toContain('Rupees One Lakh Twenty Three Thousand');
    expect(text).toContain('27ABCDE1234F1Z5');
    expect(text).toContain('Page 1 of 1');
    expect(text).not.toContain('undefined');
    expect(text).not.toContain('NaN');
  });

  it('paginates multi-item bills cleanly without overlap and keeps totals on final page only', async () => {
    const items = Array.from({ length: 46 }, (_, i) => ({
      item_name: `Medicine Sample Tablet ${i + 1} Extra Strength Extended Release 500mg`,
      batch_no: `B${String(i + 1).padStart(4, '0')}`,
      expiry: '12/27',
      qty: (i % 5) + 1,
      mrp: 45 + i,
      amount: ((i % 5) + 1) * (45 + i),
    }));
    const subtotal = items.reduce((sum, it) => sum + it.amount, 0);

    const pdf = await generateBillPdf(
      {
        id: 2,
        bill_no: '2026-2027-999',
        sale_date: '2026-12-20',
        sale_time: '10:15 AM',
        sale_type: 'Credit',
        patient_name: 'Sunita Kulkarni',
        total_amount: subtotal,
        discount: 0,
        round_off: 0,
        net_amount: subtotal,
        paid_amount: 0,
        items,
      },
      {
        name: 'SHREE SAMARTH MEDICAL AND GEN STORE',
        address: 'GHORPADE HOSPITAL, RAHURI',
        licence: '20-MH-AHM-61069',
      }
    );

    expect(pdf.pageCount).toBeGreaterThanOrEqual(2);
    expect(pdf.hasRateColumn).toBe(false);
    expect(pdf.hasGstBreakup).toBe(false);
    expect(pdf.hasOverlap).toBe(false);
    expect(pdf.totalsPage).toBe(pdf.pageCount);
    expect(pdf.itemPlacements.length).toBe(46);

    const text = extractPdfTextStreams(pdf.bytes);
    expect(text).toContain('2026-2027-999');
    expect(text).toContain(formatAmountIN2(subtotal));
    expect(text).toContain(`Page ${pdf.pageCount} of ${pdf.pageCount}`);
    expect(text).toContain('Continued on next page');
    expect(text).not.toContain('undefined');
    expect(text).not.toContain('NaN');
  });
});

describe('Native location permission on connect, reopen, and bill share logging', () => {
  it('removes LocationGateScreen and handles OS permission directly on Connect + silent reopen', async () => {
    expect(existsSync(resolve(process.cwd(), 'src/screens/LocationGateScreen.tsx'))).toBe(false);

    let osPerm: 'prompt' | 'granted' | 'denied' = 'prompt';
    let nextGrant = false;
    let requestCalls = 0;

    const adapter: LocationAdapter = {
      isNativePlatform: () => true,
      checkPermission: async () => osPerm,
      requestPermission: async () => {
        requestCalls += 1;
        osPerm = nextGrant ? 'granted' : 'denied';
        return osPerm;
      },
      getCurrentPosition: async () => ({ lat: 19.3919, lng: 74.6487, accuracy_m: 12 }),
    };

    const connectSpy = vi.fn(async (_payload: ConnectPayload): Promise<ConnectResponse> => ({
      device_id: 'mob-1',
      mobile_token: 'tok-1',
      status: 'pending',
      shop_name: 'Meera Medical',
    }));

    const fakeTraits = async () => ({
      device_name: 'Galaxy S24',
      device_model: 'SM-S921B',
      manufacturer: 'Samsung',
      platform: 'android',
      os_version: '15',
      app_version: '1.2.0',
      app_build: '12',
      install_id: 'inst-1',
      language: 'en-IN',
      timezone: 'Asia/Kolkata',
    });

    // 1. User taps Connect and denies OS permission -> stays on login with toast, no /owner/connect call
    nextGrant = false;
    const deniedRes = await connectWithNativePermission({
      licenseKey: 'LIC-123',
      deviceName: 'Galaxy S24',
      lang: 'en',
      defaults: { deviceModel: 'SM-S921B', platform: 'android' },
      locationAdapter: adapter,
      getTraits: fakeTraits,
      connectFn: connectSpy,
    });
    expect(requestCalls).toBe(1);
    expect(deniedRes.ok).toBe(false);
    if (!deniedRes.ok) {
      expect(deniedRes.toastMessage).toBe('Location permission required for security.');
    }
    expect(connectSpy).not.toHaveBeenCalled();

    // 2. If OS permanently denied ("Don't ask again"), toast directs owner to Settings > PMS Owner
    const permDeniedRes = await connectWithNativePermission({
      licenseKey: 'LIC-123',
      deviceName: 'Galaxy S24',
      lang: 'en',
      defaults: { deviceModel: 'SM-S921B', platform: 'android' },
      locationAdapter: adapter,
      getTraits: fakeTraits,
      connectFn: connectSpy,
    });
    expect(permDeniedRes.ok).toBe(false);
    if (!permDeniedRes.ok) {
      expect(permDeniedRes.toastMessage).toContain('Settings > PMS Owner');
    }
    expect(connectSpy).not.toHaveBeenCalled();

    // 3. Owner allows OS permission -> /owner/connect sends location fix directly
    osPerm = 'prompt';
    nextGrant = true;
    const okRes = await connectWithNativePermission({
      licenseKey: 'LIC-123',
      deviceName: 'Galaxy S24',
      lang: 'en',
      defaults: { deviceModel: 'SM-S921B', platform: 'android' },
      locationAdapter: adapter,
      getTraits: fakeTraits,
      connectFn: connectSpy,
    });
    expect(okRes.ok).toBe(true);
    expect(connectSpy).toHaveBeenCalledTimes(1);
    expect(connectSpy.mock.calls[0][0]).toMatchObject({
      license_key: 'LIC-123',
      location_sharing: 'granted',
      lat: 19.3919,
      lng: 74.6487,
    });

    // 4. Second app start -> silent location capture with NO permission popup
    const reqCountBeforeReopen = requestCalls;
    const silent = await captureSilentForegroundLocation(adapter);
    expect(silent.status).toBe('granted');
    expect(requestCalls).toBe(reqCountBeforeReopen);
    if (silent.status === 'granted') {
      expect(silent.fix.lat).toBeCloseTo(19.3919, 4);
    }
  });

  it('persists a stable install_id and includes EN/MR permission toasts', () => {
    const storage = new MemoryStorage();
    const first = getOrCreateStableInstallId(null, storage);
    const second = getOrCreateStableInstallId(null, storage);
    expect(first).toBeTruthy();
    expect(second).toBe(first);

    expect(TRANSLATIONS.en.locationRequiredToast).toBe('Location permission required for security.');
    expect(TRANSLATIONS.mr.locationRequiredToast).toBeTruthy();
  });

  it('posts bill share audit event and stays non-blocking on network failure', async () => {
    const fetchMock = vi.fn().mockResolvedValue(new Response(JSON.stringify({ ok: true }), { status: 200 }));
    vi.stubGlobal('fetch', fetchMock);
    try {
      await logOwnerBillShare('tok-123', {
        bill_id: 42,
        bill_no: '2026-042',
        amount: 450.5,
        share_type: 'pdf_share',
      });
      expect(fetchMock).toHaveBeenCalledTimes(1);
      const [url, init] = fetchMock.mock.calls[0];
      expect(String(url)).toContain('/owner/bill-share-log');
      expect((init as RequestInit).method).toBe('POST');
      const sent = JSON.parse(String((init as RequestInit).body));
      expect(sent.bill_no).toBe('2026-042');
      expect(sent.share_type).toBe('pdf_share');
      expect(sent.amount).toBe(450.5);

      fetchMock.mockRejectedValueOnce(new Error('offline'));
      await expect(
        logOwnerBillShare('tok-123', {
          bill_id: 43,
          bill_no: '2026-043',
          amount: 100,
          share_type: 'whatsapp_text',
        })
      ).resolves.toBeUndefined();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('formats live second-by-second sync age and offline HH:MM fallback', () => {
    const baseMs = Date.UTC(2026, 11, 20, 5, 0, 0);
    const syncedIso = new Date(baseMs).toISOString();

    expect(formatRelativeAge(syncedIso, 'en', baseMs + 2000)).toBe('just now');
    expect(formatRelativeAge(syncedIso, 'en', baseMs + 5000)).toBe('5s ago');
    expect(formatRelativeAge(syncedIso, 'en', baseMs + 42000)).toBe('42s ago');
    expect(formatRelativeAge(syncedIso, 'en', baseMs + 125000)).toBe('2m ago');

    expect(formatRelativeAge(syncedIso, 'mr', baseMs + 2000)).toBe('आत्ताच');
    expect(formatRelativeAge(syncedIso, 'mr', baseMs + 5000)).toBe('5 सेकंदांपूर्वी');

    const hhmm = formatClockHHMM(syncedIso, 'en');
    expect(hhmm).toMatch(/^\d{2}:\d{2}$/);
    expect(TRANSLATIONS.en.cachedOfflineBanner).toContain('Offline');
  });
});

describe('Connect error transparency, timeout, location safety & stale token recovery', () => {
  it('surfaces real server detail + HTTP status (401, 409, 422 array) and timeouts cleanly', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    try {
      // 401 Invalid license key
      fetchMock.mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'Invalid license key' }), {
          status: 401,
          headers: { 'Content-Type': 'application/json' },
        })
      );
      let caught401: unknown = null;
      try {
        await connectOwnerPhone({
          license_key: 'bad-key',
          device_name: 'V2117',
          device_model: 'V2117',
          platform: 'android',
        });
      } catch (e) {
        caught401 = e;
      }
      expect(caught401).toBeInstanceOf(ApiError);
      expect(formatHttpErrorMessage(caught401 as ApiError)).toBe('Invalid license key (HTTP 401)');

      // 422 Pydantic validation array detail
      fetchMock.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            detail: [{ loc: ['body', 'lat'], msg: 'Value error, Both lat and lng are required' }],
          }),
          { status: 422, headers: { 'Content-Type': 'application/json' } }
        )
      );
      let caught422: unknown = null;
      try {
        await connectOwnerPhone({
          license_key: 'lic-1',
          device_name: 'V2117',
          device_model: 'V2117',
          platform: 'android',
        });
      } catch (e) {
        caught422 = e;
      }
      expect(caught422).toBeInstanceOf(ApiError);
      expect(formatHttpErrorMessage(caught422 as ApiError)).toBe(
        'Both lat and lng are required (HTTP 422)'
      );

      // AbortError -> clean timeout message (retries once, both timeout)
      setNetworkRetryDelayForTests(5);
      fetchMock.mockRejectedValue(new DOMException('The operation was aborted', 'AbortError'));
      let caughtTimeout: unknown = null;
      try {
        await connectOwnerPhone({
          license_key: 'lic-1',
          device_name: 'V2117',
          device_model: 'V2117',
          platform: 'android',
        });
      } catch (e) {
        caughtTimeout = e;
      }
      expect(caughtTimeout).toBeInstanceOf(ApiError);
      expect((caughtTimeout as ApiError).status).toBe(0);
      expect(formatHttpErrorMessage(caughtTimeout as ApiError)).toContain('timed out');
      expect(formatHttpErrorMessage(caughtTimeout as ApiError)).not.toBe('Could not load data');
    } finally {
      setNetworkRetryDelayForTests(null);
      vi.unstubAllGlobals();
    }
  });

  it('catches native location plugin exceptions cleanly and returns GPS toast instead of crashing', async () => {
    const brokenAdapter: LocationAdapter = {
      isNativePlatform: () => true,
      checkPermission: async () => {
        throw new Error('Google Play Services location provider unavailable');
      },
      requestPermission: async () => 'denied',
      getCurrentPosition: async () => ({ lat: 0, lng: 0 }),
    };

    const locOutcome = await requestAndCaptureForegroundLocation(brokenAdapter);
    expect(locOutcome).toEqual({ status: 'gps_off', permanentlyDenied: false });

    const connectSpy = vi.fn();
    const res = await connectWithNativePermission({
      licenseKey: 'LIC-999',
      deviceName: 'V2117',
      lang: 'en',
      defaults: { deviceModel: 'V2117', platform: 'android' },
      locationAdapter: brokenAdapter,
      connectFn: connectSpy,
    });
    expect(res.ok).toBe(false);
    if (!res.ok) {
      expect(res.toastMessage).toContain('Location/GPS');
      expect(res.toastMessage).not.toBe('Could not load data');
    }
    expect(connectSpy).not.toHaveBeenCalled();
  });

  it('rejects stale/revoked tokens with exact server error detail and wipes cached summary', async () => {
    const store = new MemoryStorage();
    const originalWindow = (globalThis as { window?: unknown }).window;
    (globalThis as { window?: unknown }).window = { localStorage: store };
    writeEndpointCache('summary', { has_snapshot: true }, store);

    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    try {
      fetchMock.mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'Invalid mobile token' }), {
          status: 401,
          headers: { 'Content-Type': 'application/json' },
        })
      );
      await expect(getOwnerStatus('stale_tok')).rejects.toThrow('Invalid mobile token');

      fetchMock.mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'Mobile device access is revoked' }), {
          status: 403,
          headers: { 'Content-Type': 'application/json' },
        })
      );
      await expect(getOwnerSummary('revoked_tok')).rejects.toThrow('Mobile device access is revoked');
      expect(readEndpointCache('summary', store)).toBeNull();
    } finally {
      vi.unstubAllGlobals();
      (globalThis as { window?: unknown }).window = originalWindow;
    }
  });

  it('maps HTTP 429 cleanly to "Too many attempts. Wait X minutes." and never "Unable to reach server"', async () => {
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    try {
      // 1. Server detail "Too many attempts. Wait 12 minutes." preserved cleanly
      fetchMock.mockResolvedValueOnce(
        new Response(JSON.stringify({ detail: 'Too many attempts. Wait 12 minutes.' }), {
          status: 429,
          headers: { 'Content-Type': 'application/json', 'Retry-After': '720' },
        })
      );
      let caught1: unknown = null;
      try {
        await connectOwnerPhone({
          license_key: 'bad-key',
          device_name: 'V2117',
          device_model: 'V2117',
          platform: 'android',
        });
      } catch (e) {
        caught1 = e;
      }
      expect(caught1).toBeInstanceOf(ApiError);
      expect((caught1 as ApiError).status).toBe(429);
      expect((caught1 as ApiError).kind).toBe('rate_limit');
      expect(formatHttpErrorMessage(caught1 as ApiError)).toBe('Too many attempts. Wait 12 minutes.');
      expect(formatHttpErrorMessage(caught1 as ApiError)).not.toContain('Unable to reach server');

      // 2. Non-JSON 429 with Retry-After header formats wait minutes cleanly
      fetchMock.mockResolvedValueOnce(
        new Response('Rate limited', {
          status: 429,
          headers: { 'Retry-After': '420' },
        })
      );
      let caught2: unknown = null;
      try {
        await connectOwnerPhone({
          license_key: 'bad-key',
          device_name: 'V2117',
          device_model: 'V2117',
          platform: 'android',
        });
      } catch (e) {
        caught2 = e;
      }
      expect(caught2).toBeInstanceOf(ApiError);
      expect(formatHttpErrorMessage(caught2 as ApiError)).toBe('Too many attempts. Wait 7 minutes.');

      // 3. True network failure (after 1 auto retry) -> network message only
      setNetworkRetryDelayForTests(5);
      fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
      let caughtNet: unknown = null;
      try {
        await connectOwnerPhone({
          license_key: 'valid-key',
          device_name: 'V2117',
          device_model: 'V2117',
          platform: 'android',
        });
      } catch (e) {
        caughtNet = e;
      }
      expect(caughtNet).toBeInstanceOf(ApiError);
      expect((caughtNet as ApiError).status).toBe(0);
      expect((caughtNet as ApiError).kind).toBe('network');
      expect((caughtNet as ApiError).retried).toBe(true);
      expect(formatHttpErrorMessage(caughtNet as ApiError)).toContain('Unable to reach server');
    } finally {
      setNetworkRetryDelayForTests(null);
      vi.unstubAllGlobals();
    }
  });

  it('uses CapacitorHttp on native platforms, retries once after 2s config delay, and logs diagnostics', async () => {
    expect(NETWORK_RETRY_DELAY_MS).toBe(2000);
    setNetworkRetryDelayForTests(5);
    const nativeSpy = vi.spyOn(Capacitor, 'isNativePlatform').mockReturnValue(true);
    const capHttpSpy = vi.fn();
    setNativeHttpInvokerForTests(capHttpSpy);
    const storage = new MemoryStorage();

    try {
      // 1. Network glitch on attempt 1 -> auto-retries once -> succeeds (200)
      capHttpSpy
        .mockRejectedValueOnce(Object.assign(new Error('java.net.SocketTimeoutException: timeout'), { code: 'TIMEOUT' }))
        .mockResolvedValueOnce({
          status: 200,
          headers: { 'content-type': 'application/json' },
          url: `${API_BASE}/owner/connect`,
          data: {
            device_id: 'mob-native-1',
            mobile_token: 'tok-native-1',
            status: 'pending',
            shop_name: 'Meera Medical',
          },
        });

      const okRes = await connectOwnerPhone({
        license_key: 'LIC-OK-1',
        device_name: 'V2117',
        device_model: 'V2117',
        platform: 'android',
      });
      expect(okRes.device_id).toBe('mob-native-1');
      expect(capHttpSpy).toHaveBeenCalledTimes(2);
      expect(capHttpSpy.mock.calls[0][0].method).toBe('POST');
      expect(capHttpSpy.mock.calls[0][0].connectTimeout).toBe(15000);

      // 2. Native HTTP handles 429 + 401 cleanly
      capHttpSpy.mockResolvedValueOnce({
        status: 429,
        headers: { 'Retry-After': '540' },
        url: `${API_BASE}/owner/connect`,
        data: { detail: 'Too many attempts. Wait 9 minutes.' },
      });
      await expect(
        connectOwnerPhone({ license_key: 'bad', device_name: 'V2117' })
      ).rejects.toMatchObject({ status: 429, message: 'Too many attempts. Wait 9 minutes.' });

      capHttpSpy.mockResolvedValueOnce({
        status: 401,
        headers: {},
        url: `${API_BASE}/owner/connect`,
        data: { detail: 'Invalid license key' },
      });
      await expect(
        connectOwnerPhone({ license_key: 'bad', device_name: 'V2117' })
      ).rejects.toMatchObject({ status: 401, message: 'Invalid license key' });

      // 3. Full connectWithNativePermission logs diagnostics (step, host, transport, ping, OEM hint; never license key)
      capHttpSpy.mockRejectedValue(
        Object.assign(new Error('java.net.ConnectException: Failed to connect'), { code: 'ECONNREFUSED' })
      );
      const adapter: LocationAdapter = {
        isNativePlatform: () => true,
        checkPermission: async () => 'granted',
        requestPermission: async () => 'granted',
        getCurrentPosition: async () => ({ lat: 19.3919, lng: 74.6487, accuracy_m: 10 }),
      };
      await expect(
        connectWithNativePermission({
          licenseKey: 'SECRET-KEY-SHOULD-NOT-LOG',
          deviceName: 'V2117',
          lang: 'en',
          defaults: { deviceModel: 'V2117', platform: 'android' },
          locationAdapter: adapter,
          storage,
        })
      ).rejects.toBeInstanceOf(ApiError);

      const diag = readConnectDiagnostics(storage);
      expect(diag).not.toBeNull();
      expect(diag?.transport).toBe('native_http');
      expect(diag?.stepReached).toBe('request');
      expect(diag?.httpStatus).toBe(0);
      expect(diag?.retried).toBe(true);
      expect(diag?.serverReachable).toBe(false);
      expect(diag?.oemRestrictionHint).toBe(true);
      expect(storage.dumpAllValues()).not.toContain('SECRET-KEY-SHOULD-NOT-LOG');

      // 4. pingOwnerServer treats HTTP 401 as server reachable = true
      capHttpSpy.mockResolvedValueOnce({
        status: 401,
        headers: {},
        url: `${API_BASE}/owner/status`,
        data: { detail: 'Mobile authentication required' },
      });
      const ping = await pingOwnerServer();
      expect(ping.reachable).toBe(true);
      expect(ping.status).toBe(401);
      expect(ping.transport).toBe('native_http');
    } finally {
      setNativeHttpInvokerForTests(null);
      setNetworkRetryDelayForTests(null);
      nativeSpy.mockRestore();
    }
  });
});

describe('Feature 1: Alerts helpers, expiry share & local 9 AM notifications', () => {
  const sampleAlerts = {
    expired: [
      {
        batch_id: 1,
        item_id: 10,
        item_name: 'Crocin Advance',
        company_name: 'GSK',
        batch_no: 'CR01',
        expiry: '11/26',
        days_to_expiry: -12,
        qty: 5,
        mrp: 40,
        mrp_value: 200,
      },
    ],
    expiring_30: [
      {
        batch_id: 2,
        item_id: 11,
        item_name: 'Azithral 500',
        company_name: 'Alembic',
        batch_no: 'AZ22',
        expiry: '01/27',
        days_to_expiry: 18,
        qty: 10,
        mrp: 120,
        mrp_value: 1200,
      },
    ],
    expiring_60: [],
    expiring_90: [],
    low_stock: [
      {
        item_id: 12,
        item_name: 'Dolo 650',
        batch_no: 'DL09',
        expiry: '10/27',
        qty: 3,
        reorder_level: 20,
        mrp: 34,
        mrp_value: 102,
        active_batches: 1,
      },
    ],
    counts: { expired: 1, expiring_30: 1, expiring_60: 0, expiring_90: 0, low_stock: 1 },
    values: { expired_mrp: 200, expiring_30_mrp: 1200, expiring_60_mrp: 0, expiring_90_mrp: 0 },
  };

  it('filters alert sections accurately and handles empty alerts', () => {
    expect(getAlertFilterRows(sampleAlerts, 'expired')).toHaveLength(1);
    expect(getAlertFilterRows(sampleAlerts, 'expiring_30')).toHaveLength(1);
    expect(getAlertFilterRows(sampleAlerts, 'expiring_60')).toHaveLength(0);
    expect(getAlertFilterRows(sampleAlerts, 'low_stock')[0].item_name).toBe('Dolo 650');
    expect(getTotalAlertCount(sampleAlerts)).toBe(3);

    const withDl = {
      ...sampleAlerts,
      drug_licence_alerts: [
        {
          key: 'dl_20_expiry',
          form: 'Form 20',
          label: 'Drug Licence (Form 20)',
          licence_no: '20-MH-AHM-61069',
          expiry_iso: '2027-01-04',
          days_left: 6,
          bucket: '7d' as const,
          window_days: 7,
          severity: 'URGENT' as const,
          is_alert: true,
          is_expired: false,
          message: 'Drug Licence (Form 20) expires in 6 days (2027-01-04)',
        },
      ],
      drug_licence_counts: { total: 1, expired: 0, expiring_7: 1, expiring_30: 0, expiring_90: 0 },
    };
    expect(getDrugLicenceAlerts(withDl)).toHaveLength(1);
    expect(getAlertFilterRows(withDl, 'drug_licence')).toHaveLength(1);
    expect(getTotalAlertCount(withDl)).toBe(4);
    expect(buildDailyAlertNotificationBody(withDl, 'en')).toContain('1 drug licence alerts');

    expect(getAlertFilterRows(null, 'expired')).toEqual([]);
    expect(getTotalAlertCount(null)).toBe(0);
    expect(TRANSLATIONS.en.noAlertsEmpty).toBe('No alerts');
    expect(TRANSLATIONS.mr.noAlertsEmpty).toBeTruthy();
  });

  it('builds expiry supplier share text using synced shop name (EN & MR)', () => {
    const enText = buildExpiryShareText(sampleAlerts, 'Sai Krupa Medical', 'en');
    expect(enText).toContain('*Sai Krupa Medical*');
    expect(enText).toContain('Crocin Advance [B:CR01]');
    expect(enText).toContain('Azithral 500 [B:AZ22]');
    expect(enText).toContain('₹200');
    expect(enText).toContain('₹1,200');

    const mrText = buildExpiryShareText(sampleAlerts, 'साई कृपा मेडिकल', 'mr');
    expect(mrText).toContain('*साई कृपा मेडिकल*');
    expect(mrText).toContain('मुदत संपलेली');
    expect(mrText).toContain('३० दिवसांत मुदत संपणारी');
  });

  it('builds honest 9 AM notification text and handles denied permission / web no-op safely', async () => {
    expect(buildDailyAlertNotificationTitle('Sai Medical', 'en')).toBe('Sai Medical — Daily Alerts');
    expect(buildDailyAlertNotificationBody(sampleAlerts, 'en')).toBe(
      '1 batches expiring in 30 days (₹1,200), 1 items low stock'
    );
    expect(buildDailyAlertNotificationBody(sampleAlerts, 'mr')).toContain('₹1,200');
    expect(buildDailyAlertNotificationBody(null, 'en')).toContain('No synced alert data yet');
    expect(TRANSLATIONS.en.notifHonestCaption).toBe(
      'Uses last synced data on this phone (not real-time server push).'
    );

    // 1. Web / non-native no-op
    const webStore = new MemoryStorage();
    const webAdapter: NotificationAdapter = {
      isNativePlatform: () => false,
      checkPermission: async () => 'prompt',
      requestPermission: async () => 'granted',
      scheduleDaily: vi.fn(),
      cancel: vi.fn(),
      addActionListener: async () => async () => {},
    };
    const webOutcome = await enableDailyAlertNotification({
      alerts: sampleAlerts,
      shopName: 'Sai Medical',
      lang: 'en',
      adapter: webAdapter,
      storage: webStore,
    });
    expect(webOutcome.status).toBe('unsupported');
    expect(webAdapter.scheduleDaily).not.toHaveBeenCalled();

    // 2. Native denied permission -> safe no-op, never schedules, remembers prompt asked
    const deniedStore = new MemoryStorage();
    const scheduleSpy = vi.fn();
    const cancelSpy = vi.fn();
    const deniedAdapter: NotificationAdapter = {
      isNativePlatform: () => true,
      checkPermission: async () => 'prompt',
      requestPermission: async () => 'denied',
      scheduleDaily: scheduleSpy,
      cancel: cancelSpy,
      addActionListener: async () => async () => {},
    };
    const deniedRes = await enableDailyAlertNotification({
      alerts: sampleAlerts,
      shopName: 'Sai Medical',
      lang: 'en',
      adapter: deniedAdapter,
      storage: deniedStore,
    });
    expect(deniedRes).toEqual({ ok: false, status: 'denied' });
    expect(scheduleSpy).not.toHaveBeenCalled();

    // 3. Native granted -> schedules daily at 9:00 AM and cancels cleanly on toggle off
    const grantedStore = new MemoryStorage();
    const grantedAdapter: NotificationAdapter = {
      isNativePlatform: () => true,
      checkPermission: async () => 'granted',
      requestPermission: async () => 'granted',
      scheduleDaily: scheduleSpy,
      cancel: cancelSpy,
      addActionListener: async () => async () => {},
    };
    const okRes = await enableDailyAlertNotification({
      alerts: sampleAlerts,
      shopName: 'Sai Medical',
      lang: 'en',
      adapter: grantedAdapter,
      storage: grantedStore,
    });
    expect(okRes).toEqual({ ok: true, status: 'scheduled' });
    expect(scheduleSpy).toHaveBeenCalledWith({
      id: DAILY_ALERT_NOTIFICATION_ID,
      title: 'Sai Medical — Daily Alerts',
      body: '1 batches expiring in 30 days (₹1,200), 1 items low stock',
      hour: 9,
      minute: 0,
    });
    await disableDailyAlertNotification(grantedAdapter, grantedStore);
    expect(cancelSpy).toHaveBeenCalledWith(DAILY_ALERT_NOTIFICATION_ID);
  });
});

describe('Feature 3: WhatsApp Udhari Reminder builder', () => {
  it('normalizes 10-digit Indian numbers, keeps country codes, and rejects missing/invalid numbers', () => {
    expect(normalizeWhatsAppPhone('9876543210')).toBe('919876543210');
    expect(normalizeWhatsAppPhone('+91 98765-43210')).toBe('919876543210');
    expect(normalizeWhatsAppPhone('919876543210')).toBe('919876543210');
    expect(normalizeWhatsAppPhone('447700900123')).toBe('447700900123');
    expect(normalizeWhatsAppPhone('')).toBeNull();
    expect(normalizeWhatsAppPhone(null)).toBeNull();
    expect(normalizeWhatsAppPhone('12345')).toBeNull();
    expect(normalizeWhatsAppPhone('0000000000')).toBeNull();
  });

  it('builds exact EN & Namaste MR messages using synced shop name and disables URL without mobile', () => {
    const enMsg = buildUdhariReminderText({
      customerName: 'Ramesh Patil',
      shopName: 'Meera Medical',
      amount: 123456,
      lang: 'en',
    });
    expect(enMsg).toBe(
      'Hello Ramesh Patil, this is from Meera Medical. Your pending credit balance is Rs 1,23,456. Kindly arrange payment soon. Thank you.'
    );

    const mrMsg = buildUdhariReminderText({
      customerName: 'Ramesh Patil',
      shopName: 'Meera Medical',
      amount: 2450,
      lang: 'mr',
    });
    expect(mrMsg).toBe(
      'Namaste Ramesh Patil ji, Meera Medical se. Aapka udhari balance Rs 2,450 hai. Kripya jald bhugtan karein. Dhanyavaad.'
    );

    const validUrl = buildUdhariWhatsAppUrl({
      phone: '9822001122',
      customerName: 'Ramesh Patil',
      shopName: 'Meera Medical',
      amount: 2450,
      lang: 'mr',
    });
    expect(validUrl).toContain('https://wa.me/919822001122?text=');
    expect(decodeURIComponent(validUrl!.split('?text=')[1])).toBe(mrMsg);

    const missingUrl = buildUdhariWhatsAppUrl({
      phone: '',
      customerName: 'No Phone Customer',
      shopName: 'Meera Medical',
      amount: 500,
      lang: 'en',
    });
    expect(missingUrl).toBeNull();
    expect(TRANSLATIONS.en.noMobileNumber).toBe('No mobile number');
    expect(TRANSLATIONS.mr.noMobileNumber).toBeTruthy();
  });
});

describe('Feature 4: Reports helpers, GST Summary text/PDF & new API endpoints', () => {
  const samplePeriod = {
    label: 'Dec 2026',
    output_gst: { cgst: 600, sgst: 600, igst: 100, total: 1300 },
    input_gst: { cgst: 350, sgst: 350, igst: 50, total: 750 },
    net_payable: { cgst: 250, sgst: 250, igst: 50, total: 550 },
    sales_bill_count: 42,
    purchase_bill_count: 8,
    sales_gst_not_recorded_count: 3,
    purchase_gst_not_recorded_count: 1,
  };

  it('computes month % change with 0-last-month edge case, GST net payable, and unrecorded counts', () => {
    expect(computeMonthPctChange(12000, 10000)).toBe(20);
    expect(computeMonthPctChange(7500, 10000)).toBe(-25);
    expect(computeMonthPctChange(5000, 0)).toBeNull();
    expect(formatPctChange(20)).toBe('+20.0%');
    expect(formatPctChange(-25)).toBe('-25.0%');
    expect(formatPctChange(null)).toBe('—');

    expect(computeGstNetPayable(samplePeriod.output_gst, samplePeriod.input_gst)).toEqual({
      cgst: 250,
      sgst: 250,
      igst: 50,
      total: 550,
    });
    expect(getUnrecordedGstCounts(samplePeriod)).toEqual({
      sales: 3,
      purchases: 1,
      hasAny: true,
    });
    expect(
      getUnrecordedGstCounts({
        ...samplePeriod,
        sales_gst_not_recorded_count: 0,
        purchase_gst_not_recorded_count: 0,
      }).hasAny
    ).toBe(false);
  });

  it('generates GST summary share text and valid A4 PDF bytes with unrecorded note', async () => {
    const shareText = buildGstSummaryShareText(samplePeriod, 'Shree Sai Medical', 'en');
    expect(shareText).toContain('*Shree Sai Medical*');
    expect(shareText).toContain('GST Summary (Dec 2026)');
    expect(shareText).toContain('₹1,300.00');
    expect(shareText).toContain('₹750.00');
    expect(shareText).toContain('₹550.00');
    expect(shareText).toContain('GST not recorded: 3 sales / 1 purchase bills');

    expect(sanitizeGstFileName('Dec 2026')).toBe('GST-Summary-Dec-2026.pdf');
    const pdf = await generateGstSummaryPdf(
      samplePeriod,
      { name: 'Shree Sai Medical', gstin: '27ABCDE1234F1Z5' },
      '2026-12-28T09:00:00Z'
    );
    expect(pdf.fileName).toBe('GST-Summary-Dec-2026.pdf');
    expect(pdf.bytes.length).toBeGreaterThan(1000);
    const header = Buffer.from(pdf.bytes.subarray(0, 5)).toString('ascii');
    const tail = Buffer.from(pdf.bytes.subarray(pdf.bytes.length - 10)).toString('ascii');
    expect(header).toBe('%PDF-');
    expect(tail).toContain('%%EOF');
    const text = extractPdfTextStreams(pdf.bytes);
    expect(text).toContain('Shree Sai Medical');
    expect(text).toContain('27ABCDE1234F1Z5');
    expect(text).toContain('GST not recorded: 3 sales / 1 purchase bills');
    expect(text).not.toContain('NaN');
  });

  it('fetches & caches /owner/alerts and /owner/reports and logs new share_types', async () => {
    const store = new MemoryStorage();
    const originalWindow = (globalThis as { window?: unknown }).window;
    (globalThis as { window?: unknown }).window = { localStorage: store };
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);

    try {
      fetchMock.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            synced_at: '2026-12-28T08:00:00Z',
            shop_name: 'Sai Medical',
            alerts: {
              expired: [],
              expiring_30: [],
              expiring_60: [],
              expiring_90: [],
              low_stock: [],
              counts: { expired: 0, expiring_30: 0, expiring_60: 0, expiring_90: 0, low_stock: 0 },
              values: { expired_mrp: 0, expiring_30_mrp: 0, expiring_60_mrp: 0, expiring_90_mrp: 0 },
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        )
      );
      const alertsRes = await fetchAlerts('tok_1');
      expect(alertsRes.fromCache).toBe(false);
      expect(alertsRes.data.shop_name).toBe('Sai Medical');
      expect(readEndpointCache('alerts', store)).not.toBeNull();

      fetchMock.mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            synced_at: '2026-12-28T08:00:00Z',
            shop_name: 'Sai Medical',
            reports: {
              daily_sales_30d: [],
              month_comparison: {
                current_month_label: 'Dec 2026',
                last_month_label: 'Nov 2026',
                current_month_sales: 0,
                last_month_sales: 0,
                current_month_bills: 0,
                last_month_bills: 0,
                pct_change: null,
              },
              top_items_month: [],
              gst_summary: {
                current_month: samplePeriod,
                last_month: samplePeriod,
              },
            },
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        )
      );
      const reportsRes = await fetchReports('tok_1');
      expect(reportsRes.fromCache).toBe(false);
      expect(reportsRes.data.reports.gst_summary.current_month.label).toBe('Dec 2026');
      expect(readEndpointCache('reports', store)).not.toBeNull();

      // Offline fallback serves cached alerts & reports
      fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
      const cachedAlerts = await fetchAlerts('tok_1');
      expect(cachedAlerts.fromCache).toBe(true);
      const cachedReports = await fetchReports('tok_1');
      expect(cachedReports.fromCache).toBe(true);

      // Log all 3 new share_type values
      fetchMock.mockImplementation(async () => new Response(JSON.stringify({ ok: true }), { status: 200 }));
      fetchMock.mockClear();

      for (const share_type of ['udhari_reminder', 'expiry_share', 'gst_summary_share'] as const) {
        await logBillShare('tok_1', {
          bill_id: share_type,
          bill_no: share_type === 'expiry_share' ? 'Expiry List' : 'Label',
          amount: 550,
          share_type,
        });
      }
      expect(fetchMock).toHaveBeenCalledTimes(3);
      const loggedTypes = fetchMock.mock.calls.map(
        (c) => JSON.parse(String((c[1] as RequestInit).body)).share_type
      );
      expect(loggedTypes).toEqual(['udhari_reminder', 'expiry_share', 'gst_summary_share']);
    } finally {
      vi.unstubAllGlobals();
      (globalThis as { window?: unknown }).window = originalWindow;
    }
  });
});
