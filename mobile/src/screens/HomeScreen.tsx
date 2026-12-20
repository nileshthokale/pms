import {
  AlertCircle,
  ArrowDownLeft,
  ArrowUpRight,
  Landmark,
  Package,
  TrendingUp,
} from 'lucide-react';
import type { Lang, PartyType, StockFilter, SummaryResponse } from '../types';
import { t } from '../i18n/translations';
import { formatINR, formatNumberIN } from '../utils/format';
import { SkeletonList } from '../components/SkeletonList';
import { EmptySnapshotCard, SyncStatusBar } from '../components/SyncStatusBar';

interface HomeScreenProps {
  lang: Lang;
  data: SummaryResponse | null;
  loading: boolean;
  fromCache: boolean;
  cachedAt: string | null;
  error: string | null;
  nowMs?: number;
  onRefresh: () => void;
  onOpenStockFilter: (filter: StockFilter) => void;
  onOpenUdhari: (type: PartyType) => void;
}

export function HomeScreen({
  lang,
  data,
  loading,
  fromCache,
  cachedAt,
  error,
  nowMs,
  onRefresh,
  onOpenStockFilter,
  onOpenUdhari,
}: HomeScreenProps) {
  const strings = t(lang);
  const hasSnapshot = Boolean(data?.has_snapshot);
  const s = data?.summary;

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

          {/* Expiry & Low Stock Alert Pills */}
          <div className="card">
            <div className="card-header-row">
              <h2 className="section-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <AlertCircle size={16} color="var(--teal-700)" />
                {strings.stockAlertsTitle}
              </h2>
              <button
                type="button"
                onClick={() => onOpenStockFilter('all')}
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

            <div className="alert-pills-grid">
              <button
                type="button"
                className="alert-pill danger"
                onClick={() => onOpenStockFilter('expired')}
              >
                <span>{strings.expiredLabel}</span>
                <span className="alert-pill-count tabular-nums">
                  {formatNumberIN(s?.expired_count, hasSnapshot)}
                </span>
              </button>

              <button
                type="button"
                className="alert-pill warn"
                onClick={() => onOpenStockFilter('expiring_30')}
              >
                <span>{strings.expiring30Label}</span>
                <span className="alert-pill-count tabular-nums">
                  {formatNumberIN(s?.expiring_30_count, hasSnapshot)}
                </span>
              </button>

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

              <button
                type="button"
                className="alert-pill warn"
                onClick={() => onOpenStockFilter('low_stock')}
              >
                <span>{strings.lowStockLabel}</span>
                <span className="alert-pill-count tabular-nums">
                  {formatNumberIN(s?.low_stock_count, hasSnapshot)}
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
