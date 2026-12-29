import {
  AlertCircle,
  ArrowDownLeft,
  ArrowUpRight,
  BarChart3,
  ClipboardList,
  IndianRupee,
  Landmark,
  Package,
  TrendingUp,
} from 'lucide-react';
import type { AlertsPayload, Lang, PartyType, StockFilter, SummaryResponse, TabKey } from '../types';
import type { AlertFilterKey } from './AlertsScreen';
import { t } from '../i18n/translations';
import { formatINR, formatNumberIN } from '../utils/format';
import { SkeletonList } from '../components/SkeletonList';
import { EmptySnapshotCard, SyncStatusBar } from '../components/SyncStatusBar';

interface HomeScreenProps {
  lang: Lang;
  data: SummaryResponse | null;
  alerts?: AlertsPayload | null;
  loading: boolean;
  fromCache: boolean;
  cachedAt: string | null;
  error: string | null;
  nowMs?: number;
  onRefresh: () => void;
  onOpenStockFilter: (filter: StockFilter) => void;
  onOpenAlerts: (filter?: AlertFilterKey) => void;
  onOpenUdhari: (type: PartyType) => void;
  onNavigateTab: (tab: TabKey) => void;
}

export function HomeScreen({
  lang,
  data,
  alerts,
  loading,
  fromCache,
  cachedAt,
  error,
  nowMs,
  onRefresh,
  onOpenStockFilter,
  onOpenAlerts,
  onOpenUdhari,
  onNavigateTab,
}: HomeScreenProps) {
  const strings = t(lang);
  const hasSnapshot = Boolean(data?.has_snapshot);
  const s = data?.summary;
  const expiredCount = alerts?.counts?.expired ?? data?.alerts_summary?.counts?.expired ?? s?.expired_count;
  const exp30Count = alerts?.counts?.expiring_30 ?? data?.alerts_summary?.counts?.expiring_30 ?? s?.expiring_30_count;
  const lowStockCount = alerts?.counts?.low_stock ?? data?.alerts_summary?.counts?.low_stock ?? s?.low_stock_count;
  const expiredMrp = alerts?.values?.expired_mrp ?? data?.alerts_summary?.values?.expired_mrp;
  const exp30Mrp = alerts?.values?.expiring_30_mrp ?? data?.alerts_summary?.values?.expiring_30_mrp;
  const dlAlerts =
    alerts?.drug_licence_alerts ?? data?.alerts_summary?.drug_licence_alerts ?? [];
  const topDlAlert = dlAlerts.length > 0 ? dlAlerts[0] : null;

  return (
    <>
      <SyncStatusBar
        lang={lang}
        lastSyncedAt={data?.last_synced_at}
        fromCache={fromCache}
        cachedAt={cachedAt}
        error={error}
        nowMs={nowMs}
        onRetry={onRefresh}
      />

      {loading && !data ? (
        <SkeletonList variant="home" />
      ) : !loading && data && !hasSnapshot ? (
        <EmptySnapshotCard lang={lang} onRefresh={onRefresh} />
      ) : (
        <>
          {/* Non-blocking Drug Licence Expiry Banner (90 / 30 / 7 / Expired) */}
          {topDlAlert && (
            <button
              type="button"
              className={`banner ${
                topDlAlert.bucket === 'expired' || topDlAlert.bucket === '7d'
                  ? 'error'
                  : 'warn'
              }`}
              style={{ width: '100%', textAlign: 'left', cursor: 'pointer' }}
              onClick={() => onOpenAlerts('drug_licence')}
            >
              <AlertCircle size={17} style={{ flexShrink: 0, marginTop: 2 }} />
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={{ fontWeight: 800, fontSize: '0.82rem' }}>
                  {topDlAlert.is_expired || topDlAlert.bucket === 'expired'
                    ? strings.dlBannerExpired
                    : strings.dlBannerExpiring}
                  {dlAlerts.length > 1 ? ` (${dlAlerts.length})` : ''}
                </div>
                <div style={{ fontSize: '0.76rem', marginTop: 2 }}>
                  {topDlAlert.message ||
                    `${topDlAlert.label} (${topDlAlert.expiry_iso})`}
                </div>
              </div>
              <span className="badge badge-teal" style={{ alignSelf: 'center' }}>
                {strings.viewAll}
              </span>
            </button>
          )}

          {/* Today's Sale & Purchase */}
          <div className="metric-grid-2">
            <div className="card card-teal">
              <div
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  justifyContent: 'space-between',
                  fontSize: '0.78rem',
                  color: '#CCFBF1',
                  fontWeight: 600,
                }}
              >
                <span>{strings.todaySale}</span>
                <TrendingUp size={16} />
              </div>
              <div className="hero-amount tabular-nums" style={{ marginTop: 6 }}>
                {formatINR(s?.today_sales, { synced: hasSnapshot })}
              </div>
              <div style={{ marginTop: 6, fontSize: '0.76rem', color: '#CCFBF1' }} className="tabular-nums">
                {hasSnapshot
                  ? `${formatNumberIN(s?.today_sales_count ?? 0, true)} ${strings.billsCount}`
                  : '—'}
              </div>
            </div>

            <div className="card">
              <div className="muted-label">{strings.todayPurchase}</div>
              <div className="metric-amount tabular-nums">
                {formatINR(s?.today_purchase, { synced: hasSnapshot })}
              </div>
              <div className="metric-sub tabular-nums">
                {hasSnapshot
                  ? `${formatNumberIN(s?.today_purchase_count ?? 0, true)} ${strings.billsCount}`
                  : '—'}
              </div>
            </div>
          </div>

          {/* Cash + Bank Card */}
          <div className="card">
            <div className="card-header-row" style={{ marginBottom: 4 }}>
              <span className="muted-label" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Landmark size={15} color="var(--teal-700)" />
                {strings.cashPlusBank}
              </span>
              {data?.business_date && (
                <span className="badge badge-teal tabular-nums">{data.business_date}</span>
              )}
            </div>
            <div className="hero-amount tabular-nums" style={{ color: 'var(--teal-800)' }}>
              {formatINR(s?.cash_plus_bank, { synced: hasSnapshot })}
            </div>

            <div className="sub-split-row">
              <div className="sub-split-item">
                <span className="muted-label">{strings.cashLabel}</span>
                <span className="sub-split-val tabular-nums">
                  {formatINR(s?.cash_balance, { synced: hasSnapshot })}
                </span>
              </div>
              <div className="sub-split-item">
                <span className="muted-label">{strings.bankLabel}</span>
                <span className="sub-split-val tabular-nums">
                  {formatINR(s?.bank_balance, { synced: hasSnapshot })}
                </span>
              </div>
            </div>
          </div>

          {/* Customer Receivable & Supplier Payable quick tiles */}
          <div className="metric-grid-2">
            <button
              type="button"
              className="item-card-btn"
              onClick={() => onOpenUdhari('customer')}
            >
              <div
                className="muted-label"
                style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}
              >
                <span>{strings.customerReceivable}</span>
                <ArrowDownLeft size={15} color="var(--green-text)" />
              </div>
              <div
                className="metric-amount tabular-nums"
                style={{ color: 'var(--green-text)' }}
              >
                {formatINR(s?.customer_outstanding_total, { synced: hasSnapshot })}
              </div>
            </button>

            <button
              type="button"
              className="item-card-btn"
              onClick={() => onOpenUdhari('supplier')}
            >
              <div
                className="muted-label"
                style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}
              >
                <span>{strings.supplierPayable}</span>
                <ArrowUpRight size={15} color="var(--red-text)" />
              </div>
              <div
                className="metric-amount tabular-nums"
                style={{ color: 'var(--red-text)' }}
              >
                {formatINR(s?.supplier_outstanding_total, { synced: hasSnapshot })}
              </div>
            </button>
          </div>

          {/* Compact Alert Summary Banner Cards (taps straight into Alerts) */}
          <div className="card">
            <div className="card-header-row">
              <h2 className="section-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <AlertCircle size={16} color="var(--teal-700)" />
                {strings.stockAlertsTitle}
              </h2>
              <button
                type="button"
                onClick={() => onOpenAlerts('expired')}
                style={{
                  border: 'none',
                  background: 'transparent',
                  color: 'var(--teal-700)',
                  fontWeight: 700,
                  fontSize: '0.8rem',
                  minHeight: 36,
                }}
              >
                {strings.viewAll}
              </button>
            </div>

            <div className="alert-summary-grid-3">
              <button
                type="button"
                className="alert-summary-card red"
                onClick={() => onOpenAlerts('expired')}
              >
                <span className="alert-summary-label">{strings.homeAlertsExpired}</span>
                <span className="alert-summary-val tabular-nums">
                  {formatNumberIN(expiredCount, hasSnapshot || Boolean(alerts))}
                </span>
                {typeof expiredMrp === 'number' && (
                  <span className="tabular-nums" style={{ fontSize: '0.67rem', fontWeight: 700 }}>
                    {formatINR(expiredMrp, { synced: true })}
                  </span>
                )}
              </button>

              <button
                type="button"
                className="alert-summary-card orange"
                onClick={() => onOpenAlerts('expiring_30')}
              >
                <span className="alert-summary-label">{strings.homeAlerts30d}</span>
                <span className="alert-summary-val tabular-nums">
                  {formatNumberIN(exp30Count, hasSnapshot || Boolean(alerts))}
                </span>
                {typeof exp30Mrp === 'number' && (
                  <span className="tabular-nums" style={{ fontSize: '0.67rem', fontWeight: 700 }}>
                    {formatINR(exp30Mrp, { synced: true })}
                  </span>
                )}
              </button>

              <button
                type="button"
                className="alert-summary-card yellow"
                onClick={() => onOpenAlerts('low_stock')}
              >
                <span className="alert-summary-label">{strings.homeAlertsLowStock}</span>
                <span className="alert-summary-val tabular-nums">
                  {formatNumberIN(lowStockCount, hasSnapshot || Boolean(alerts))}
                </span>
                <span style={{ fontSize: '0.62rem', fontWeight: 600 }}>
                  {strings.alertLowStockNote}
                </span>
              </button>
            </div>

            <div className="alert-pills-grid" style={{ marginTop: 10 }}>
              <button
                type="button"
                className="alert-pill warn"
                onClick={() => onOpenStockFilter('expiring_60')}
              >
                <span>{strings.expiring60Label}</span>
                <span className="alert-pill-count tabular-nums">
                  {formatNumberIN(s?.expiring_60_count, hasSnapshot)}
                </span>
              </button>

              <button
                type="button"
                className="alert-pill info"
                onClick={() => onOpenStockFilter('expiring_90')}
              >
                <span>{strings.expiring90Label}</span>
                <span className="alert-pill-count tabular-nums">
                  {formatNumberIN(s?.expiring_90_count, hasSnapshot)}
                </span>
              </button>
            </div>

            {hasSnapshot && (
              <div className="sub-split-row">
                <div className="sub-split-item">
                  <span className="muted-label">{strings.totalStockLabel}</span>
                  <span className="sub-split-val tabular-nums">
                    {formatNumberIN(s?.total_stock_items, hasSnapshot)}
                  </span>
                </div>
                <div className="sub-split-item">
                  <span className="muted-label">{strings.stockMrpValueLabel}</span>
                  <span className="sub-split-val tabular-nums">
                    {formatINR(s?.total_stock_value_mrp, { synced: hasSnapshot })}
                  </span>
                </div>
              </div>
            )}
          </div>

          {/* Quick Access Tiles (keeps Udhari, Bills, Stock, Reports 1 tap away) */}
          <div className="quick-nav-grid" aria-label={strings.quickLinksTitle}>
            <button
              type="button"
              className="quick-nav-btn"
              onClick={() => onOpenUdhari('customer')}
            >
              <IndianRupee size={18} color="var(--teal-700)" />
              <span>{strings.navUdhari}</span>
            </button>
            <button
              type="button"
              className="quick-nav-btn"
              onClick={() => onNavigateTab('bills')}
            >
              <ClipboardList size={18} color="var(--teal-700)" />
              <span>{strings.navBills}</span>
            </button>
            <button
              type="button"
              className="quick-nav-btn"
              onClick={() => onOpenStockFilter('all')}
            >
              <Package size={18} color="var(--teal-700)" />
              <span>{strings.navStock}</span>
            </button>
            <button
              type="button"
              className="quick-nav-btn"
              onClick={() => onNavigateTab('reports')}
            >
              <BarChart3 size={18} color="var(--teal-700)" />
              <span>{strings.navReports}</span>
            </button>
          </div>

          {/* Top 5 Items Sold Today */}
          <div className="card">
            <div className="card-header-row">
              <h2 className="section-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Package size={16} color="var(--teal-700)" />
                {strings.topItemsTodayTitle}
              </h2>
            </div>

            {!hasSnapshot ? (
              <div className="muted-label">—</div>
            ) : !s?.top_items || s.top_items.length === 0 ? (
              <div className="muted-label">{strings.noSalesToday}</div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                {s.top_items.slice(0, 5).map((item, idx) => (
                  <div
                    key={`${item.item_id ?? item.item_name}-${idx}`}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 10,
                      padding: '8px 0',
                      borderBottom:
                        idx < Math.min(5, s.top_items!.length) - 1
                          ? '1px solid var(--border)'
                          : 'none',
                    }}
                  >
                    <div style={{ minWidth: 0, flex: 1 }}>
                      <div
                        style={{
                          fontWeight: 700,
                          fontSize: '0.88rem',
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        {idx + 1}. {item.item_name}
                      </div>
                      <div className="muted-label tabular-nums">
                        {strings.qtyUnit}: {formatNumberIN(item.qty, true)}
                      </div>
                    </div>
                    <div className="tabular-nums" style={{ fontWeight: 800, fontSize: '0.92rem' }}>
                      {formatINR(item.amount, { synced: true })}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </>
      )}
    </>
  );
}
