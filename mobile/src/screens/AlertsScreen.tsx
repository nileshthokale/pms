import { useState } from 'react';
import {
  AlertTriangle,
  Bell,
  CheckCircle2,
  FileWarning,
  MessageCircle,
  X,
} from 'lucide-react';
import type {
  AlertBatch,
  AlertLowStock,
  AlertsPayload,
  AlertsResponse,
  DrugLicenceAlert,
  Lang,
} from '../types';
import { t } from '../i18n/translations';
import { logOwnerBillShare } from '../services/api';
import { formatINR, formatNumberIN } from '../utils/format';
import { buildExpiryShareText, buildWhatsAppShareUrl } from '../utils/whatsapp';
import { SkeletonList } from '../components/SkeletonList';
import { EmptySnapshotCard, SyncStatusBar } from '../components/SyncStatusBar';

export type AlertFilterKey =
  | 'expired'
  | 'expiring_30'
  | 'expiring_60'
  | 'expiring_90'
  | 'low_stock'
  | 'drug_licence';

export function getDrugLicenceAlerts(
  alerts: AlertsPayload | null | undefined
): DrugLicenceAlert[] {
  return Array.isArray(alerts?.drug_licence_alerts)
    ? alerts.drug_licence_alerts
    : [];
}

export function getAlertFilterRows(
  alerts: AlertsPayload | null | undefined,
  filter: 'drug_licence'
): DrugLicenceAlert[];
export function getAlertFilterRows(
  alerts: AlertsPayload | null | undefined,
  filter: Exclude<AlertFilterKey, 'drug_licence'>
): Array<AlertBatch | AlertLowStock>;
export function getAlertFilterRows(
  alerts: AlertsPayload | null | undefined,
  filter: AlertFilterKey
): Array<AlertBatch | AlertLowStock | DrugLicenceAlert>;
export function getAlertFilterRows(
  alerts: AlertsPayload | null | undefined,
  filter: AlertFilterKey
): Array<AlertBatch | AlertLowStock | DrugLicenceAlert> {
  if (!alerts) return [];
  if (filter === 'expired') return alerts.expired || [];
  if (filter === 'expiring_30') return alerts.expiring_30 || [];
  if (filter === 'expiring_60') return alerts.expiring_60 || [];
  if (filter === 'expiring_90') return alerts.expiring_90 || [];
  if (filter === 'drug_licence') return getDrugLicenceAlerts(alerts);
  return alerts.low_stock || [];
}

export function getTotalAlertCount(alerts: AlertsPayload | null | undefined): number {
  if (!alerts) return 0;
  const dlCount = Number(
    alerts.drug_licence_counts?.total ?? alerts.drug_licence_alerts?.length ?? 0
  );
  return (
    Number(alerts.counts?.expired ?? alerts.expired?.length ?? 0) +
    Number(alerts.counts?.expiring_30 ?? alerts.expiring_30?.length ?? 0) +
    Number(alerts.counts?.low_stock ?? alerts.low_stock?.length ?? 0) +
    dlCount
  );
}

interface AlertsScreenProps {
  lang: Lang;
  token: string;
  shopName?: string;
  initialFilter?: AlertFilterKey;
  data: AlertsResponse | null;
  loading: boolean;
  fromCache: boolean;
  cachedAt: string | null;
  error: string | null;
  nowMs?: number;
  showNotifBanner?: boolean;
  onEnableNotif?: () => void;
  onDismissNotifBanner?: () => void;
  onRefresh: () => void;
}

export function AlertsScreen({
  lang,
  token,
  shopName,
  initialFilter = 'expired',
  data,
  loading,
  fromCache,
  cachedAt,
  error,
  nowMs,
  showNotifBanner = false,
  onEnableNotif,
  onDismissNotifBanner,
  onRefresh,
}: AlertsScreenProps) {
  const strings = t(lang);
  const [filter, setFilter] = useState<AlertFilterKey>(initialFilter);
  const [visibleLimit, setVisibleLimit] = useState<number>(60);
  const [selectedRow, setSelectedRow] = useState<{
    kind: AlertFilterKey;
    item: AlertBatch | AlertLowStock;
  } | null>(null);
  const [shareNotice, setShareNotice] = useState<string | null>(null);

  const selectFilter = (next: AlertFilterKey) => {
    setFilter(next);
    setVisibleLimit(60);
  };

  const syncedAt = data?.synced_at ?? data?.last_synced_at ?? null;
  const alerts = data?.alerts;
  const resolvedShopName = (data?.shop_name || shopName || '').trim();

  const expiredCount = Number(alerts?.counts?.expired ?? alerts?.expired?.length ?? 0);
  const exp30Count = Number(alerts?.counts?.expiring_30 ?? alerts?.expiring_30?.length ?? 0);
  const exp60Count = Number(alerts?.counts?.expiring_60 ?? alerts?.expiring_60?.length ?? 0);
  const exp90Count = Number(alerts?.counts?.expiring_90 ?? alerts?.expiring_90?.length ?? 0);
  const lowStockCount = Number(alerts?.counts?.low_stock ?? alerts?.low_stock?.length ?? 0);
  const dlAlerts = getDrugLicenceAlerts(alerts);
  const dlCount = Number(alerts?.drug_licence_counts?.total ?? dlAlerts.length ?? 0);

  const anyAlertsAtAll =
    expiredCount + exp30Count + exp60Count + exp90Count + lowStockCount + dlCount > 0;

  const rows = getAlertFilterRows(alerts, filter);
  const visibleRows = rows.slice(0, visibleLimit);
  const hasMoreRows = rows.length > visibleRows.length;

  const filterChips: Array<{
    key: AlertFilterKey;
    label: string;
    count: number;
    tone: string;
  }> = [
    ...(dlCount > 0
      ? [{ key: 'drug_licence' as AlertFilterKey, label: strings.dlFilterChip, count: dlCount, tone: 'red' }]
      : []),
    { key: 'expired', label: strings.alertFilterExpired, count: expiredCount, tone: 'red' },
    { key: 'expiring_30', label: strings.alertFilter30d, count: exp30Count, tone: 'orange' },
    { key: 'expiring_60', label: strings.alertFilter60d, count: exp60Count, tone: 'amber' },
    { key: 'expiring_90', label: strings.alertFilter90d, count: exp90Count, tone: 'sky' },
    { key: 'low_stock', label: strings.alertFilterLowStock, count: lowStockCount, tone: 'yellow' },
  ];

  const getBadgeStyle = (kind: AlertFilterKey) => {
    if (kind === 'expired' || kind === 'drug_licence') return 'badge-red';
    if (kind === 'expiring_30') return 'badge-orange';
    if (kind === 'expiring_60') return 'badge-amber';
    if (kind === 'expiring_90') return 'badge-sky';
    return 'badge-amber';
  };

  const getDlBadgeInfo = (dl: DrugLicenceAlert): { className: string; label: string } => {
    if (dl.bucket === 'expired') return { className: 'badge-red', label: strings.dlCriticalBadge };
    if (dl.bucket === '7d') return { className: 'badge-red', label: strings.dlUrgentBadge };
    if (dl.bucket === '30d') return { className: 'badge-orange', label: strings.dlWarningBadge };
    return { className: 'badge-sky', label: strings.dlNoticeBadge };
  };

  const formatDaysLabel = (days: number | null | undefined): string => {
    if (days === null || days === undefined || Number.isNaN(days)) return '—';
    if (days < 0) {
      return strings.expiredDaysAgo.replace('{n}', String(Math.abs(days)));
    }
    if (days === 0) return strings.expiresToday;
    return strings.expiresInDays.replace('{n}', String(days));
  };

  const canShareExpiry = Boolean(alerts && (expiredCount > 0 || exp30Count > 0));
  const handleShareExpiryList = () => {
    if (!alerts || !canShareExpiry) return;
    const text = buildExpiryShareText(alerts, resolvedShopName, lang);
    const url = buildWhatsAppShareUrl(text);
    const totalRisk =
      Number(alerts.values?.expired_mrp ?? 0) +
      Number(alerts.values?.expiring_30_mrp ?? 0);

    setShareNotice(strings.expiryShareOpening);
    window.setTimeout(() => setShareNotice(null), 2500);

    void logOwnerBillShare(token, {
      bill_id: 'expiry_list',
      bill_no: 'Expiry List',
      amount: Math.round(totalRisk * 100) / 100,
      share_type: 'expiry_share',
    });

    if (typeof window !== 'undefined') {
      window.open(url, '_blank', 'noopener,noreferrer');
    }
  };

  const currentRiskValue =
    filter === 'expired'
      ? alerts?.values?.expired_mrp
      : filter === 'expiring_30'
        ? alerts?.values?.expiring_30_mrp
        : filter === 'expiring_60'
          ? alerts?.values?.expiring_60_mrp
          : filter === 'expiring_90'
            ? alerts?.values?.expiring_90_mrp
            : null;

  return (
    <>
      <SyncStatusBar
        lang={lang}
        lastSyncedAt={syncedAt}
        fromCache={fromCache}
        cachedAt={cachedAt}
        error={error}
        nowMs={nowMs}
        onRetry={onRefresh}
      />

      {showNotifBanner && (
        <div className="card" style={{ background: 'var(--teal-50)', borderColor: 'var(--teal-200)' }}>
          <div style={{ display: 'flex', gap: 10, alignItems: 'flex-start' }}>
            <Bell size={20} color="var(--teal-700)" style={{ flexShrink: 0, marginTop: 2 }} />
            <div style={{ flex: 1 }}>
              <div style={{ fontWeight: 700, fontSize: '0.88rem', color: 'var(--teal-900)' }}>
                {strings.notifBannerTitle}
              </div>
              <div className="muted-label" style={{ marginTop: 3, lineHeight: 1.4 }}>
                {strings.notifBannerBody}
              </div>
              <div style={{ display: 'flex', gap: 8, marginTop: 10 }}>
                <button
                  type="button"
                  className="btn btn-primary"
                  style={{ minHeight: 40, padding: '6px 12px', fontSize: '0.8rem' }}
                  onClick={onEnableNotif}
                >
                  {strings.notifEnableBtn}
                </button>
                <button
                  type="button"
                  className="btn btn-outline"
                  style={{ minHeight: 40, padding: '6px 12px', fontSize: '0.8rem' }}
                  onClick={onDismissNotifBanner}
                >
                  {strings.notifNotNowBtn}
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Compact 3-up Summary Cards */}
      {alerts && (
        <div className="alert-summary-grid-3">
          <button
            type="button"
            className="alert-summary-card red"
            onClick={() => selectFilter('expired')}
          >
            <span className="alert-summary-label">{strings.alertFilterExpired}</span>
            <span className="alert-summary-val tabular-nums">
              {formatNumberIN(expiredCount, true)}
            </span>
            <span className="tabular-nums" style={{ fontSize: '0.68rem', fontWeight: 700 }}>
              {formatINR(alerts.values?.expired_mrp ?? 0, { synced: true })}
            </span>
          </button>

          <button
            type="button"
            className="alert-summary-card orange"
            onClick={() => selectFilter('expiring_30')}
          >
            <span className="alert-summary-label">{strings.alertFilter30d}</span>
            <span className="alert-summary-val tabular-nums">
              {formatNumberIN(exp30Count, true)}
            </span>
            <span className="tabular-nums" style={{ fontSize: '0.68rem', fontWeight: 700 }}>
              {formatINR(alerts.values?.expiring_30_mrp ?? 0, { synced: true })}
            </span>
          </button>

          <button
            type="button"
            className="alert-summary-card yellow"
            onClick={() => selectFilter('low_stock')}
          >
            <span className="alert-summary-label">{strings.alertFilterLowStock}</span>
            <span className="alert-summary-val tabular-nums">
              {formatNumberIN(lowStockCount, true)}
            </span>
            <span style={{ fontSize: '0.64rem', fontWeight: 600 }}>
              {strings.alertLowStockNote}
            </span>
          </button>
        </div>
      )}

      {/* Drug Licence Expiry Alerts Banner (90 / 30 / 7 / Expired) */}
      {dlAlerts.length > 0 && filter !== 'drug_licence' && (
        <div
          className="card"
          style={{
            background: dlAlerts.some((d) => d.bucket === 'expired' || d.bucket === '7d')
              ? 'var(--red-bg)'
              : dlAlerts.some((d) => d.bucket === '30d')
                ? 'var(--orange-bg)'
                : 'var(--sky-bg)',
            borderColor: dlAlerts.some((d) => d.bucket === 'expired' || d.bucket === '7d')
              ? 'var(--red-border)'
              : dlAlerts.some((d) => d.bucket === '30d')
                ? 'var(--orange-border)'
                : 'var(--border)',
          }}
        >
          <div className="card-header-row" style={{ marginBottom: 6 }}>
            <h2 className="section-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
              <FileWarning size={16} color="var(--red-text)" />
              {strings.dlAlertsTitle}
            </h2>
            <span className={`badge ${getDlBadgeInfo(dlAlerts[0]).className} tabular-nums`}>
              {formatNumberIN(dlCount, true)}
            </span>
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            {dlAlerts.map((dl, idx) => {
              const bInfo = getDlBadgeInfo(dl);
              return (
                <div
                  key={`${dl.key || dl.form}-${idx}`}
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    justifyContent: 'space-between',
                    gap: 8,
                    fontSize: '0.8rem',
                  }}
                >
                  <div style={{ minWidth: 0 }}>
                    <strong>{dl.label}</strong>
                    {dl.licence_no ? ` (${dl.licence_no})` : ''}
                    <div className="muted-label tabular-nums">
                      {strings.expiryLabel}: {dl.expiry_iso} · {formatDaysLabel(dl.days_left)}
                    </div>
                  </div>
                  <span className={`badge ${bInfo.className}`}>{bInfo.label}</span>
                </div>
              );
            })}
          </div>
          <div className="muted-label" style={{ marginTop: 6, fontSize: '0.7rem' }}>
            {strings.dlNoBillingBlockNote}
          </div>
        </div>
      )}

      {/* Share Expiry List to Supplier */}
      <button
        type="button"
        className="btn btn-whatsapp btn-full"
        onClick={handleShareExpiryList}
        disabled={!canShareExpiry}
      >
        <MessageCircle size={18} />
        {strings.shareExpiryToSupplier}
      </button>

      {shareNotice && (
        <div className="banner teal" role="status">
          <span>{shareNotice}</span>
        </div>
      )}

      {/* Filter Pills */}
      <div className="chip-scroll" role="tablist" aria-label={strings.alertsTitle}>
        {filterChips.map((chip) => {
          const active = filter === chip.key;
          return (
            <button
              key={chip.key}
              type="button"
              role="tab"
              aria-selected={active}
              className={`filter-chip ${active ? 'active' : ''}`}
              onClick={() => selectFilter(chip.key)}
            >
              <span>{chip.label}</span>
              <span className="tabular-nums" style={{ opacity: active ? 0.95 : 0.75 }}>
                ({formatNumberIN(chip.count, true)})
              </span>
            </button>
          );
        })}
      </div>

      {/* Section Sub-banner */}
      {filter === 'expiring_60' && (
        <div className="muted-label" style={{ paddingLeft: 2 }}>{strings.alertRange31To60}</div>
      )}
      {filter === 'expiring_90' && (
        <div className="muted-label" style={{ paddingLeft: 2 }}>{strings.alertRange61To90}</div>
      )}
      {filter === 'low_stock' && (
        <div className="muted-label" style={{ paddingLeft: 2 }}>{strings.alertLowStockNote}</div>
      )}
      {typeof currentRiskValue === 'number' && rows.length > 0 && (
        <div className="kv-row" style={{ padding: '4px 2px', borderBottom: 'none' }}>
          <span className="muted-label">{strings.mrpValueAtRisk}</span>
          <strong className="tabular-nums">{formatINR(currentRiskValue, { synced: true })}</strong>
        </div>
      )}

      {/* Rows */}
      {loading && !data ? (
        <SkeletonList variant="list" count={5} />
      ) : !loading && data && !syncedAt && !anyAlertsAtAll ? (
        <EmptySnapshotCard lang={lang} onRefresh={onRefresh} />
      ) : !anyAlertsAtAll && !loading ? (
        <div className="card" style={{ textAlign: 'center', padding: '28px 16px' }}>
          <CheckCircle2 size={36} color="var(--green-text)" style={{ marginBottom: 8 }} />
          <div style={{ fontWeight: 800, fontSize: '1rem' }}>{strings.noAlertsEmpty}</div>
        </div>
      ) : rows.length === 0 && !loading ? (
        <div className="card" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
          {strings.noAlertsInCategory}
        </div>
      ) : (
        <div className="list-stack">
          {filter === 'drug_licence'
            ? (visibleRows as DrugLicenceAlert[]).map((dl, idx) => {
                const bInfo = getDlBadgeInfo(dl);
                return (
                  <div key={`${dl.key || dl.form}-${idx}`} className="card">
                    <div
                      style={{
                        display: 'flex',
                        alignItems: 'flex-start',
                        justifyContent: 'space-between',
                        gap: 8,
                      }}
                    >
                      <div style={{ minWidth: 0, flex: 1 }}>
                        <div className="item-title">{dl.label}</div>
                        {dl.licence_no && (
                          <div className="muted-label tabular-nums" style={{ marginTop: 2 }}>
                            {strings.drugLicenceLabel}: {dl.licence_no}
                          </div>
                        )}
                      </div>
                      <span className={`badge ${bInfo.className}`}>{bInfo.label}</span>
                    </div>
                    <div className="kv-row" style={{ marginTop: 8 }}>
                      <span className="kv-key">{strings.expiryLabel}</span>
                      <span className="kv-val tabular-nums">
                        {dl.expiry_iso} ({formatDaysLabel(dl.days_left)})
                      </span>
                    </div>
                    <div className="muted-label" style={{ marginTop: 6, fontSize: '0.72rem' }}>
                      {strings.dlNoBillingBlockNote}
                    </div>
                  </div>
                );
              })
            : (visibleRows as Array<AlertBatch | AlertLowStock>).map((row, idx) => {
            const isLow = filter === 'low_stock';
            const batchRow = row as AlertBatch;
            const lowRow = row as AlertLowStock;
            const mrpVal =
              typeof row.mrp_value === 'number' && Number.isFinite(row.mrp_value)
                ? row.mrp_value
                : typeof row.mrp === 'number' && Number.isFinite(row.mrp)
                  ? Math.max(0, row.qty) * row.mrp
                  : null;

            return (
              <button
                key={`${batchRow.batch_id ?? row.item_id ?? row.item_name}-${idx}`}
                type="button"
                className="item-card-btn"
                onClick={() => setSelectedRow({ kind: filter, item: row })}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'flex-start',
                    justifyContent: 'space-between',
                    gap: 8,
                  }}
                >
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div className="item-title">{row.item_name}</div>
                    {row.company_name && (
                      <div className="muted-label" style={{ marginTop: 2 }}>
                        {row.company_name}
                      </div>
                    )}
                  </div>
                  <span className={`badge ${getBadgeStyle(filter)} tabular-nums`}>
                    {isLow
                      ? `${strings.qtyLabel}: ${formatNumberIN(row.qty, true)}`
                      : formatDaysLabel(batchRow.days_to_expiry)}
                  </span>
                </div>

                <div className="item-meta-grid">
                  <div>
                    <span className="meta-kv-label">{strings.batchLabel}</span>
                    <span className="meta-kv-val tabular-nums">{row.batch_no || '—'}</span>
                    <div className="muted-label tabular-nums" style={{ fontSize: '0.7rem' }}>
                      {strings.expiryLabel}: {row.expiry || '—'}
                    </div>
                  </div>
                  <div>
                    <span className="meta-kv-label">
                      {isLow ? strings.reorderLabel : strings.qtyLabel}
                    </span>
                    <span className="meta-kv-val tabular-nums">
                      {isLow
                        ? formatNumberIN(lowRow.reorder_level ?? 0, true)
                        : formatNumberIN(row.qty, true)}
                    </span>
                    {!isLow && typeof row.reorder_level === 'number' && row.reorder_level > 0 && (
                      <div className="muted-label tabular-nums" style={{ fontSize: '0.7rem' }}>
                        {strings.reorderLabel}: {formatNumberIN(row.reorder_level, true)}
                      </div>
                    )}
                  </div>
                  <div style={{ textAlign: 'right' }}>
                    <span className="meta-kv-label">{strings.mrpValueAtRisk}</span>
                    <span className="meta-kv-val tabular-nums">
                      {formatINR(mrpVal, { synced: true })}
                    </span>
                  </div>
                </div>
              </button>
            );
          })}
          {hasMoreRows && (
            <button
              type="button"
              className="btn btn-outline btn-full"
              onClick={() => setVisibleLimit((n) => n + 60)}
            >
              {strings.loadMore} ({formatNumberIN(rows.length - visibleRows.length, true)})
            </button>
          )}
        </div>
      )}

      {/* Row Detail Sheet */}
      {selectedRow && (
        <div
          className="sheet-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={strings.alertDetailTitle}
          onClick={(e) => {
            if (e.target === e.currentTarget) setSelectedRow(null);
          }}
        >
          <div className="sheet-panel">
            <div className="sheet-header">
              <div style={{ minWidth: 0 }}>
                <div style={{ fontWeight: 800, fontSize: '1rem', display: 'flex', alignItems: 'center', gap: 6 }}>
                  <AlertTriangle size={16} color="var(--teal-700)" />
                  {strings.alertDetailTitle}
                </div>
                <div className="muted-label">{selectedRow.item.item_name}</div>
              </div>
              <button
                type="button"
                className="icon-btn-plain"
                onClick={() => setSelectedRow(null)}
                aria-label={strings.close}
              >
                <X size={20} />
              </button>
            </div>
            <div className="sheet-body">
              <div className="card">
                <div className="kv-row">
                  <span className="kv-key">{strings.itemsCount}</span>
                  <span className="kv-val">{selectedRow.item.item_name}</span>
                </div>
                {selectedRow.item.company_name && (
                  <div className="kv-row">
                    <span className="kv-key">Company</span>
                    <span className="kv-val">{selectedRow.item.company_name}</span>
                  </div>
                )}
                <div className="kv-row">
                  <span className="kv-key">{strings.batchLabel}</span>
                  <span className="kv-val tabular-nums">{selectedRow.item.batch_no || '—'}</span>
                </div>
                <div className="kv-row">
                  <span className="kv-key">{strings.expiryLabel}</span>
                  <span className="kv-val tabular-nums">{selectedRow.item.expiry || '—'}</span>
                </div>
                {selectedRow.kind !== 'low_stock' && (
                  <div className="kv-row">
                    <span className="kv-key">{strings.alertsTitle}</span>
                    <span className="kv-val">
                      <span className={`badge ${getBadgeStyle(selectedRow.kind)} tabular-nums`}>
                        {formatDaysLabel((selectedRow.item as AlertBatch).days_to_expiry)}
                      </span>
                    </span>
                  </div>
                )}
                <div className="kv-row">
                  <span className="kv-key">{strings.qtyLabel}</span>
                  <span className="kv-val tabular-nums">
                    {formatNumberIN(selectedRow.item.qty, true)}
                  </span>
                </div>
                <div className="kv-row">
                  <span className="kv-key">{strings.reorderLabel}</span>
                  <span className="kv-val tabular-nums">
                    {typeof selectedRow.item.reorder_level === 'number'
                      ? formatNumberIN(selectedRow.item.reorder_level, true)
                      : '—'}
                  </span>
                </div>
                {'active_batches' in selectedRow.item &&
                  typeof selectedRow.item.active_batches === 'number' && (
                    <div className="kv-row">
                      <span className="kv-key">{strings.activeBatchesLabel}</span>
                      <span className="kv-val tabular-nums">
                        {formatNumberIN(selectedRow.item.active_batches, true)}
                      </span>
                    </div>
                  )}
                <div className="kv-row">
                  <span className="kv-key">{strings.mrpLabel}</span>
                  <span className="kv-val tabular-nums">
                    {formatINR(selectedRow.item.mrp, { synced: true })}
                  </span>
                </div>
                <div className="kv-row">
                  <span className="kv-key">{strings.mrpValueAtRisk}</span>
                  <span className="kv-val tabular-nums" style={{ color: 'var(--teal-800)' }}>
                    {formatINR(
                      selectedRow.item.mrp_value ??
                        (typeof selectedRow.item.mrp === 'number'
                          ? Math.max(0, selectedRow.item.qty) * selectedRow.item.mrp
                          : null),
                      { synced: true }
                    )}
                  </span>
                </div>
              </div>
            </div>
          </div>
        </div>
      )}
    </>
  );
}
