import { describe, expect, it } from 'vitest';
import { API_BASE } from '../config';
import { TRANSLATIONS, t } from '../i18n/translations';
import { detectDeviceDefaults, formatINR, formatNumberIN } from '../utils/format';
import { buildBillWhatsAppText, buildWhatsAppShareUrl } from '../utils/whatsapp';
import {
  clearAuthAndCache,
  getStoredLang,
  getStoredToken,
  readEndpointCache,
  setStoredLang,
  setStoredSession,
  type StorageLike,
  writeEndpointCache,
} from '../utils/storage';
import { ApiError, getOwnerSummary } from '../services/api';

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
});
