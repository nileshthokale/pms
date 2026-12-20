import { useCallback, useEffect, useState } from 'react';
import { Clock, MonitorCheck, RefreshCw, XCircle } from 'lucide-react';
import { STATUS_POLL_INTERVAL_MS } from '../config';
import type { Lang, OwnerStatusResponse } from '../types';
import { t } from '../i18n/translations';
import { ApiError, formatHttpErrorMessage, getOwnerStatus } from '../services/api';
import { LanguageToggle } from '../components/LanguageToggle';

interface PendingScreenProps {
  token: string;
  shopName: string;
  deviceName: string;
  lang: Lang;
  onChangeLang: (lang: Lang) => void;
  onApproved: (status: OwnerStatusResponse) => void;
  onRevoked: (reason: string, isExpired?: boolean) => void;
  onCancel: () => void;
}

export function PendingScreen({
  token,
  shopName,
  deviceName,
  lang,
  onChangeLang,
  onApproved,
  onRevoked,
  onCancel,
}: PendingScreenProps) {
  const strings = t(lang);
  const [checking, setChecking] = useState(false);
  const [lastError, setLastError] = useState<string | null>(null);
  const [liveShopName, setLiveShopName] = useState(shopName);
  const [liveDeviceName, setLiveDeviceName] = useState(deviceName);

  const checkNow = useCallback(async () => {
    setChecking(true);
    try {
      const st = await getOwnerStatus(token);
      setLastError(null);
      if (st.shop_name) setLiveShopName(st.shop_name);
      if (st.device_name) setLiveDeviceName(st.device_name);

      if (!st.license_valid) {
        onRevoked(
          st.reason || strings.defaultRevokedReason,
          (st.license_status || '').toUpperCase() === 'EXPIRED'
        );
        return;
      }
      if (st.status === 'approved') {
        onApproved(st);
        return;
      }
      if (st.status === 'revoked') {
        onRevoked(st.reason || strings.defaultRevokedReason, false);
      }
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        onRevoked(formatHttpErrorMessage(err), err.kind === 'expired');
        return;
      }
      if (err instanceof ApiError) {
        setLastError(formatHttpErrorMessage(err));
      } else if (err instanceof Error) {
        setLastError(err.message);
      }
    } finally {
      setChecking(false);
    }
  }, [token, onApproved, onRevoked, strings.defaultRevokedReason]);

  useEffect(() => {
    void checkNow();
    const timer = window.setInterval(() => {
      void checkNow();
    }, STATUS_POLL_INTERVAL_MS);
    return () => window.clearInterval(timer);
  }, [checkNow]);

  return (
    <div className="auth-screen">
      <header className="auth-hero">
        <div className="app-header-row" style={{ marginBottom: 12 }}>
          <div style={{ fontWeight: 800, fontSize: '1.02rem' }}>
            {strings.appName}
          </div>
          <LanguageToggle lang={lang} onChange={onChangeLang} variant="header" />
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <Clock size={26} />
          <h1 style={{ margin: 0, fontSize: '1.28rem', fontWeight: 800 }}>
            {strings.pendingTitle}
          </h1>
        </div>
      </header>

      <main className="auth-body">
        <div className="card">
          <div className="kv-row">
            <span className="kv-key">{strings.pendingShopLabel}</span>
            <span className="kv-val">{liveShopName || '—'}</span>
          </div>
          <div className="kv-row">
            <span className="kv-key">{strings.pendingDeviceLabel}</span>
            <span className="kv-val">{liveDeviceName || '—'}</span>
          </div>
        </div>

        <div className="card" style={{ borderColor: 'var(--teal-200)', background: 'var(--teal-50)' }}>
          <div style={{ display: 'flex', gap: 10, alignItems: 'flex-start' }}>
            <MonitorCheck size={22} color="var(--teal-800)" style={{ flexShrink: 0, marginTop: 2 }} />
            <div>
              <div style={{ fontWeight: 800, color: 'var(--teal-900)', marginBottom: 4 }}>
                {strings.pendingInstructionTitle}
              </div>
              <div style={{ fontSize: '0.88rem', lineHeight: 1.5, color: 'var(--teal-900)' }}>
                {strings.pendingInstructionBody}
              </div>
            </div>
          </div>
        </div>

        {lastError && (
          <div className="banner warn" role="status">
            <span>{lastError}</span>
          </div>
        )}

        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'center',
            gap: 8,
            color: 'var(--text-secondary)',
            fontSize: '0.82rem',
            padding: '4px 0',
          }}
        >
          <RefreshCw size={15} className={checking ? 'spin' : ''} />
          <span>{strings.checkingEvery4s}</span>
        </div>

        <button
          type="button"
          className="btn btn-primary btn-full"
          onClick={() => void checkNow()}
          disabled={checking}
        >
          <RefreshCw size={17} className={checking ? 'spin' : ''} />
          {checking ? strings.checkingStatus : strings.checkStatusNow}
        </button>

        <button
          type="button"
          className="btn btn-outline btn-full"
          onClick={onCancel}
        >
          <XCircle size={17} />
          {strings.cancelUseAnotherKey}
        </button>
      </main>
    </div>
  );
}
