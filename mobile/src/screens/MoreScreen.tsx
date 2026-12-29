import { useState } from 'react';
import {
  Activity,
  BarChart3,
  Bell,
  Building2,
  ChevronRight,
  ClipboardList,
  Clock,
  Globe,
  IndianRupee,
  LogOut,
  Package,
  RefreshCw,
  ShieldCheck,
  Smartphone,
} from 'lucide-react';
import { APP_PHASE_LABEL } from '../config';
import type {
  ConnectAttemptDiagnostics,
  Lang,
  ServerPingResult,
  ShopProfile,
  StoredDeviceMeta,
  TabKey,
} from '../types';
import { t } from '../i18n/translations';
import { getActiveTransportKind, getApiBaseHost, pingOwnerServer } from '../services/api';
import { formatSyncTimestamp } from '../utils/format';
import { readConnectDiagnostics } from '../utils/storage';
import { LanguageToggle } from '../components/LanguageToggle';

interface MoreScreenProps {
  lang: Lang;
  onChangeLang: (lang: Lang) => void;
  shop?: ShopProfile | null;
  hasSnapshot: boolean;
  lastSyncedAt?: string | null;
  deviceMeta: StoredDeviceMeta | null;
  notifEnabled: boolean;
  notifStatusHint?: string | null;
  onToggleNotif: (next: boolean) => Promise<void>;
  onNavigateTab: (tab: TabKey) => void;
  onLogout: () => Promise<void>;
}

export function MoreScreen({
  lang,
  onChangeLang,
  shop,
  hasSnapshot,
  lastSyncedAt,
  deviceMeta,
  notifEnabled,
  notifStatusHint,
  onToggleNotif,
  onNavigateTab,
  onLogout,
}: MoreScreenProps) {
  const strings = t(lang);
  const [loggingOut, setLoggingOut] = useState(false);
  const [notifBusy, setNotifBusy] = useState(false);
  const [lastDiag] = useState<ConnectAttemptDiagnostics | null>(() => readConnectDiagnostics());
  const [pinging, setPinging] = useState(false);
  const [pingResult, setPingResult] = useState<ServerPingResult | null>(null);

  const handleToggleNotif = async () => {
    if (notifBusy) return;
    setNotifBusy(true);
    try {
      await onToggleNotif(!notifEnabled);
    } finally {
      setNotifBusy(false);
    }
  };

  const handleRunPing = async () => {
    setPinging(true);
    try {
      const res = await pingOwnerServer();
      setPingResult(res);
    } finally {
      setPinging(false);
    }
  };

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
      {/* Quick Navigation Links */}
      <div className="card">
        <div className="card-header-row" style={{ marginBottom: 2 }}>
          <h2 className="section-title">{strings.quickLinksTitle}</h2>
        </div>
        <div>
          {(
            [
              { key: 'udhari', label: strings.udhariTitle, Icon: IndianRupee },
              { key: 'bills', label: strings.billsTitle, Icon: ClipboardList },
              { key: 'alerts', label: strings.alertsTitle, Icon: Bell },
              { key: 'stock', label: strings.stockTitle, Icon: Package },
              { key: 'reports', label: strings.reportsTitle, Icon: BarChart3 },
            ] as Array<{ key: TabKey; label: string; Icon: typeof Package }>
          ).map(({ key, label, Icon }) => (
            <button
              key={key}
              type="button"
              className="more-link-row"
              onClick={() => onNavigateTab(key)}
            >
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 10 }}>
                <Icon size={18} color="var(--teal-700)" />
                <span>{label}</span>
              </span>
              <ChevronRight size={17} color="var(--text-muted)" />
            </button>
          ))}
        </div>
      </div>

      {/* Daily 9 AM Local Notification Toggle */}
      <div className="card">
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
          }}
        >
          <div style={{ minWidth: 0, flex: 1 }}>
            <div
              className="section-title"
              style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
            >
              <Bell size={17} color="var(--teal-700)" />
              {strings.notifToggleLabel}
            </div>
            <div className="muted-label" style={{ marginTop: 4, lineHeight: 1.35 }}>
              {strings.notifHonestCaption}
            </div>
          </div>

          <button
            type="button"
            role="switch"
            aria-checked={notifEnabled}
            aria-label={strings.notifToggleLabel}
            className={`toggle-switch ${notifEnabled ? 'on' : ''}`}
            disabled={notifBusy}
            onClick={() => void handleToggleNotif()}
          >
            <span className="toggle-switch-knob" />
          </button>
        </div>
        {notifStatusHint && (
          <div className="muted-label" style={{ marginTop: 8, color: 'var(--amber-text)' }}>
            {notifStatusHint}
          </div>
        )}
      </div>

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
        {shop?.dl_20_expiry && (
          <div className="kv-row">
            <span className="kv-key">{strings.dlForm20ExpiryLabel}</span>
            <span className="kv-val tabular-nums">{shop.dl_20_expiry}</span>
          </div>
        )}
        {shop?.dl_21_expiry && (
          <div className="kv-row">
            <span className="kv-key">{strings.dlForm21ExpiryLabel}</span>
            <span className="kv-val tabular-nums">{shop.dl_21_expiry}</span>
          </div>
        )}
        {shop?.dl_20c_expiry && (
          <div className="kv-row">
            <span className="kv-key">{strings.dlForm20cExpiryLabel}</span>
            <span className="kv-val tabular-nums">{shop.dl_20c_expiry}</span>
          </div>
        )}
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

      {/* Diagnostics */}
      <div className="card">
        <div className="card-header-row">
          <h2
            className="section-title"
            style={{ display: 'inline-flex', alignItems: 'center', gap: 7 }}
          >
            <Activity size={17} color="var(--teal-700)" />
            {strings.diagnosticsTitle}
          </h2>
          <button
            type="button"
            className="btn btn-outline"
            style={{ minHeight: 34, padding: '4px 10px', fontSize: '0.76rem' }}
            onClick={() => void handleRunPing()}
            disabled={pinging}
          >
            <RefreshCw size={13} className={pinging ? 'spin' : ''} />
            {pinging ? strings.diagnosticsPinging : strings.diagnosticsRunPing}
          </button>
        </div>

        <div className="kv-row">
          <span className="kv-key">{strings.diagnosticsApiHost}</span>
          <span className="kv-val tabular-nums">{lastDiag?.apiBaseHost || getApiBaseHost()}</span>
        </div>
        <div className="kv-row">
          <span className="kv-key">{strings.diagnosticsTransport}</span>
          <span className="kv-val">
            {(lastDiag?.transport || getActiveTransportKind()) === 'native_http'
              ? 'CapacitorHttp (Native)'
              : 'Web Fetch'}
          </span>
        </div>

        {lastDiag ? (
          <>
            <div className="kv-row">
              <span className="kv-key">{strings.diagnosticsLastAttempt}</span>
              <span className="kv-val tabular-nums">
                {formatSyncTimestamp(lastDiag.timestamp, lang)}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-key">{strings.diagnosticsStepReached}</span>
              <span className="kv-val">
                {lastDiag.stepReached}
                {lastDiag.retried ? ' (retried)' : ''}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-key">{strings.diagnosticsHttpStatus}</span>
              <span className="kv-val tabular-nums">
                {lastDiag.httpStatus !== null
                  ? String(lastDiag.httpStatus)
                  : lastDiag.errorType || '—'}
              </span>
            </div>
            <div className="kv-row">
              <span className="kv-key">{strings.diagnosticsServerReachable}</span>
              <span className="kv-val">
                {pingResult
                  ? pingResult.reachable
                    ? `${strings.diagnosticsYes} (HTTP ${pingResult.status})`
                    : `${strings.diagnosticsNo}${pingResult.errorMessage ? ` — ${pingResult.errorMessage}` : ''}`
                  : lastDiag.serverReachable === true
                    ? `${strings.diagnosticsYes} (HTTP ${lastDiag.pingStatus ?? 'OK'})`
                    : lastDiag.serverReachable === false
                      ? `${strings.diagnosticsNo}${lastDiag.pingError ? ` — ${lastDiag.pingError}` : ''}`
                      : '—'}
              </span>
            </div>
            {lastDiag.errorMessage && (
              <div style={{ fontSize: '0.76rem', color: 'var(--red-text)', marginTop: 6 }}>
                {lastDiag.errorMessage}
              </div>
            )}
            {(lastDiag.oemRestrictionHint || (pingResult && !pingResult.reachable)) && (
              <div className="banner warn" style={{ marginTop: 8, fontSize: '0.76rem' }}>
                <span>{strings.diagnosticsOemNote}</span>
              </div>
            )}
          </>
        ) : (
          <>
            {pingResult && (
              <div className="kv-row">
                <span className="kv-key">{strings.diagnosticsServerReachable}</span>
                <span className="kv-val">
                  {pingResult.reachable
                    ? `${strings.diagnosticsYes} (HTTP ${pingResult.status})`
                    : `${strings.diagnosticsNo}${pingResult.errorMessage ? ` — ${pingResult.errorMessage}` : ''}`}
                </span>
              </div>
            )}
            <div style={{ fontSize: '0.8rem', color: 'var(--text-muted)', marginTop: 4 }}>
              {strings.diagnosticsNoAttempt}
            </div>
          </>
        )}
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
