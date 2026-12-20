import { describe, expect, it, vi } from 'vitest';
import { inflateSync } from 'node:zlib';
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
import {
  LocationAccessError,
  type LocationAdapter,
  evaluateLocationGateOnOpen,
  hasAcceptedLocationConsent,
  requestConsentAndCaptureLocation,
} from '../utils/location';
import { buildBillWhatsAppText, buildWhatsAppShareUrl } from '../utils/whatsapp';
import {
  clearAuthAndCache,
  getStoredDeviceMeta,
  getStoredLang,
  getStoredToken,
  readEndpointCache,
  setStoredLang,
  setStoredSession,
  updateStoredDeviceMeta,
  type StorageLike,
  writeEndpointCache,
} from '../utils/storage';
import {
  ApiError,
  getOwnerBills,
  getOwnerStock,
  getOwnerSummary,
  logOwnerBillShare,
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

describe('Location security gate, device traits, and bill share logging', () => {
  it('requires one-time disclosure, asks permission once, and silently sends fix on reopen', async () => {
    const storage = new MemoryStorage();
    let osPerm: 'prompt' | 'granted' | 'denied' = 'prompt';
    let requestCalls = 0;

    const adapter: LocationAdapter = {
      isNativePlatform: () => true,
      checkPermission: async () => osPerm,
      requestPermission: async () => {
        requestCalls += 1;
        osPerm = 'granted';
        return osPerm;
      },
      getCurrentPosition: async () => ({ lat: 19.3919, lng: 74.6487, accuracy_m: 14 }),
      exitApp: async () => true,
    };

    // First boot requires disclosure without popping OS permission
    const first = await evaluateLocationGateOnOpen(adapter, storage);
    expect(first.status).toBe('needs_disclosure');
    expect(requestCalls).toBe(0);
    expect(hasAcceptedLocationConsent(storage)).toBe(false);

    // Owner clicks [Allow Location] -> OS prompt triggered once, location captured
    const allowed = await requestConsentAndCaptureLocation(adapter, storage);
    expect(allowed.status).toBe('granted');
    expect(requestCalls).toBe(1);
    expect(hasAcceptedLocationConsent(storage)).toBe(true);
    if (allowed.status === 'granted') {
      expect(allowed.fix.lat).toBeCloseTo(19.3919, 4);
      expect(allowed.fix.lng).toBeCloseTo(74.6487, 4);
    }

    // Reopening app checks silently and captures fix with NO second permission popup
    const reopen = await evaluateLocationGateOnOpen(adapter, storage);
    expect(reopen.status).toBe('granted');
    expect(requestCalls).toBe(1);

    // Revoking OS permission later immediately blocks access
    osPerm = 'denied';
    const revoked = await evaluateLocationGateOnOpen(adapter, storage);
    expect(revoked.status).toBe('blocked');
    if (revoked.status === 'blocked') {
      expect(revoked.reason).toBe('denied');
    }

    // Restoring OS permission but turning GPS off still blocks until enabled
    osPerm = 'granted';
    adapter.getCurrentPosition = async () => {
      throw new LocationAccessError('gps_off', 'GPS disabled');
    };
    const gpsOff = await evaluateLocationGateOnOpen(adapter, storage);
    expect(gpsOff.status).toBe('blocked');
    if (gpsOff.status === 'blocked') {
      expect(gpsOff.reason).toBe('gps_off');
    }
  });

  it('persists a stable install_id and translates EN/MR location disclosure text', () => {
    const storage = new MemoryStorage();
    const first = getOrCreateStableInstallId(null, storage);
    const second = getOrCreateStableInstallId(null, storage);
    expect(first).toBeTruthy();
    expect(second).toBe(first);

    expect(TRANSLATIONS.en.locationDisclosureText).toContain('Desktop software is not affected.');
    expect(TRANSLATIONS.mr.locationDisclosureText).toContain('डेस्कटॉप सॉफ्टवेअरवर कोणताही परिणाम होत नाही.');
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
