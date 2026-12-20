import { AlertTriangle, Clock, RefreshCw, WifiOff } from 'lucide-react';
import type { Lang } from '../types';
import { t } from '../i18n/translations';
import { formatClockHHMM, formatRelativeAge, formatSyncTimestamp } from '../utils/format';

interface SyncStatusBarProps {
  lang: Lang;
  lastSyncedAt?: string | null;
  fromCache?: boolean;
  cachedAt?: string | null;
  error?: string | null;
  nowMs?: number;
  onRetry?: () => void;
}

export function SyncStatusBar({
  lang,
  lastSyncedAt,
  fromCache,
  cachedAt,
  error,
  nowMs,
  onRetry,
}: SyncStatusBarProps) {
  const strings = t(lang);

  if (error) {
    return (
      <div className="banner error" role="alert">
        <AlertTriangle size={18} style={{ flexShrink: 0, marginTop: 1 }} />
        <div style={{ flex: 1 }}>
          <div style={{ fontWeight: 700 }}>{strings.loadErrorTitle}</div>
          <div>{error}</div>
        </div>
        {onRetry && (
          <button
            type="button"
            className="btn btn-outline"
            style={{ minHeight: 38, padding: '6px 10px', fontSize: '0.78rem' }}
            onClick={onRetry}
          >
            <RefreshCw size={14} />
            {strings.retry}
          </button>
        )}
      </div>
    );
  }

  if (fromCache) {
    const refIso = lastSyncedAt || cachedAt;
    const hhmm = formatClockHHMM(refIso, lang);
    const labelTime = formatSyncTimestamp(refIso, lang);
    return (
      <div className="banner warn" role="status">
        <WifiOff size={17} style={{ flexShrink: 0, marginTop: 1 }} />
        <div>
          <div style={{ fontWeight: 700 }}>
            {hhmm ? `${strings.cachedOfflineBanner} ${hhmm}` : strings.cachedOfflineBanner}
          </div>
          <div>
            {strings.lastSynced}: {labelTime}
          </div>
        </div>
      </div>
    );
  }

  if (!lastSyncedAt) {
    return null;
  }

  const relAge = formatRelativeAge(lastSyncedAt, lang, nowMs);

  return (
    <div className="banner teal" role="status" style={{ padding: '8px 12px' }}>
      <Clock size={15} style={{ flexShrink: 0, marginTop: 2 }} />
      <span>
        {strings.lastSynced}:{' '}
        <strong>{relAge ? `${relAge} (${formatClockHHMM(lastSyncedAt, lang) || formatSyncTimestamp(lastSyncedAt, lang)})` : formatSyncTimestamp(lastSyncedAt, lang)}</strong>
      </span>
    </div>
  );
}

interface EmptySnapshotCardProps {
  lang: Lang;
  onRefresh?: () => void;
}

export function EmptySnapshotCard({ lang, onRefresh }: EmptySnapshotCardProps) {
  const strings = t(lang);
  return (
    <div className="card" style={{ textAlign: 'center', padding: '24px 16px' }}>
      <div
        style={{
          width: 52,
          height: 52,
          borderRadius: 16,
          background: 'var(--teal-50)',
          color: 'var(--teal-700)',
          display: 'inline-flex',
          alignItems: 'center',
          justifyContent: 'center',
          marginBottom: 10,
        }}
      >
        <Clock size={26} />
      </div>
      <h3 style={{ margin: '0 0 6px', fontSize: '1rem' }}>
        {strings.noSnapshotTitle}
      </h3>
      <p
        style={{
          margin: '0 0 14px',
          fontSize: '0.84rem',
          color: 'var(--text-secondary)',
          lineHeight: 1.45,
        }}
      >
        {strings.noSnapshotDesc}
      </p>
      {onRefresh && (
        <button type="button" className="btn btn-outline" onClick={onRefresh}>
          <RefreshCw size={16} />
          {strings.refresh}
        </button>
      )}
    </div>
  );
}
