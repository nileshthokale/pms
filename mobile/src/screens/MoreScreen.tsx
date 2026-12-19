import { useState } from 'react';
import {
  Building2,
  Clock,
  Globe,
  LogOut,
  ShieldCheck,
  Smartphone,
} from 'lucide-react';
import { APP_PHASE_LABEL } from '../config';
import type { Lang, ShopProfile, StoredDeviceMeta } from '../types';
import { t } from '../i18n/translations';
import { formatSyncTimestamp } from '../utils/format';
import { LanguageToggle } from '../components/LanguageToggle';

interface MoreScreenProps {
  lang: Lang;
  onChangeLang: (lang: Lang) => void;
  shop?: ShopProfile | null;
  hasSnapshot: boolean;
  lastSyncedAt?: string | null;
  deviceMeta: StoredDeviceMeta | null;
  onLogout: () => Promise<void>;
}

export function MoreScreen({
  lang,
  onChangeLang,
  shop,
  hasSnapshot,
  lastSyncedAt,
  deviceMeta,
  onLogout,
}: MoreScreenProps) {
  const strings = t(lang);
  const [loggingOut, setLoggingOut] = useState(false);

  const handleLogoutClick = async () => {
    setLoggingOut(true);
    try {
      await onLogout();
    } finally {
      setLoggingOut(false);
    }
  };

  return (
    <>
      {/* Language Switcher */}
      <div className="card">
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
          }}
        >
          <span
            className="section-title"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
          >
            <Globe size={17} color="var(--teal-700)" />
            {strings.languageLabel}
          </span>
          <LanguageToggle lang={lang} onChange={onChangeLang} variant="light" />
        </div>
      </div>

      {/* Shop Details */}
      <div className="card">
        <div className="card-header-row">
          <h2
            className="section-title"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
          >
            <Building2 size={17} color="var(--teal-700)" />
            {strings.shopDetailsTitle}
          </h2>
        </div>

        <div className="kv-row">
          <span className="kv-key">{strings.pendingShopLabel}</span>
          <span className="kv-val">
            {shop?.name || deviceMeta?.shop_name || '—'}
          </span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.addressLabel}</span>
          <span className="kv-val">{shop?.address || '—'}</span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.phoneLabel}</span>
          <span className="kv-val tabular-nums">{shop?.phone || '—'}</span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.gstinLabel}</span>
          <span className="kv-val tabular-nums">{shop?.gstin || '—'}</span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.drugLicenceLabel}</span>
          <span className="kv-val">{shop?.licence || '—'}</span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.financialYearLabel}</span>
          <span className="kv-val tabular-nums">{shop?.financial_year || '—'}</span>
        </div>
      </div>

      {/* Sync Status */}
      <div className="card">
        <div className="card-header-row">
          <h2
            className="section-title"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
          >
            <Clock size={17} color="var(--teal-700)" />
            {strings.syncStatusTitle}
          </h2>
          <span className={`badge ${hasSnapshot ? 'badge-green' : 'badge-amber'}`}>
            {hasSnapshot ? strings.syncStatusReady : strings.syncStatusPendingSnapshot}
          </span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.lastSynced}</span>
          <span className="kv-val tabular-nums">
            {formatSyncTimestamp(lastSyncedAt, lang)}
          </span>
        </div>
      </div>

      {/* App / Device Status */}
      <div className="card">
        <div className="card-header-row">
          <h2
            className="section-title"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
          >
            <Smartphone size={17} color="var(--teal-700)" />
            {strings.appDeviceStatusTitle}
          </h2>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.pendingDeviceLabel}</span>
          <span className="kv-val">{deviceMeta?.device_name || '—'}</span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.deviceStatusLabel}</span>
          <span className="kv-val">
            <span className="badge badge-green">{strings.approvedStatus}</span>
          </span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.accessModeLabel}</span>
          <span className="kv-val">
            <span className="badge badge-teal">
              <ShieldCheck size={12} />
              {strings.phaseBadge || APP_PHASE_LABEL}
            </span>
          </span>
        </div>
      </div>

      {/* Logout Button */}
      <button
        type="button"
        className="btn btn-danger-outline btn-full"
        onClick={() => void handleLogoutClick()}
        disabled={loggingOut}
      >
        <LogOut size={18} />
        {loggingOut ? strings.loggingOut : strings.logoutButton}
      </button>
    </>
  );
}
