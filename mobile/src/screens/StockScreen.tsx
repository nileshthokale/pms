import { Search, X } from 'lucide-react';
import type { Lang, StockFilter, StockItem, StockResponse } from '../types';
import { t } from '../i18n/translations';
import { formatINR, formatNumberIN } from '../utils/format';
import { SkeletonList } from '../components/SkeletonList';
import { EmptySnapshotCard, SyncStatusBar } from '../components/SyncStatusBar';

interface StockScreenProps {
  lang: Lang;
  search: string;
  onSearchChange: (q: string) => void;
  filter: StockFilter;
  onFilterChange: (f: StockFilter) => void;
  data: StockResponse | null;
  loading: boolean;
  loadingMore?: boolean;
  hasMore?: boolean;
  onLoadMore?: () => void;
  fromCache: boolean;
  cachedAt: string | null;
  error: string | null;
  nowMs?: number;
  onRefresh: () => void;
}

function getExpiryBadge(
  item: StockItem,
  lang: Lang
): { label: string; className: string } | null {
  const strings = t(lang);
  const days = item.days_to_expiry;
  if (days === null || days === undefined || Number.isNaN(days)) {
    return item.expiry
      ? { label: item.expiry, className: 'badge-slate' }
      : null;
  }
  if (days < 0) {
    return {
      label: strings.expiredDaysAgo.replace('{n}', String(Math.abs(days))),
      className: 'badge-red',
    };
  }
  if (days === 0) {
    return { label: strings.expiresToday, className: 'badge-red' };
  }
  if (days <= 30) {
    return {
      label: strings.expiresInDays.replace('{n}', String(days)),
      className: 'badge-amber',
    };
  }
  if (days <= 90) {
    return {
      label: strings.expiresInDays.replace('{n}', String(days)),
      className: 'badge-sky',
    };
  }
  return {
    label: strings.expiresInDays.replace('{n}', String(days)),
    className: 'badge-green',
  };
}

export function StockScreen({
  lang,
  search,
  onSearchChange,
  filter,
  onFilterChange,
  data,
  loading,
  loadingMore = false,
  hasMore = false,
  onLoadMore,
  fromCache,
  cachedAt,
  error,
  nowMs,
  onRefresh,
}: StockScreenProps) {
  const strings = t(lang);
  const counts = data?.counts || {};
  const hasSnapshot = Boolean(data?.has_snapshot);

  const chips: Array<{ key: StockFilter; label: string; count?: number }> = [
    { key: 'all', label: strings.filterAll, count: counts.all },
    { key: 'low_stock', label: strings.filterLowStock, count: counts.low_stock },
    { key: 'expiring_30', label: strings.filterExp30, count: counts.expiring_30 },
    { key: 'expiring_60', label: strings.filterExp60, count: counts.expiring_60 },
    { key: 'expiring_90', label: strings.filterExp90, count: counts.expiring_90 },
    { key: 'expired', label: strings.filterExpired, count: counts.expired },
  ];

  const items = data?.items || [];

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

      <div className="search-box">
        <Search size={18} className="search-icon" />
        <input
          type="search"
          className="search-input"
          placeholder={strings.stockSearchPlaceholder}
          value={search}
          onChange={(e) => onSearchChange(e.target.value)}
          aria-label={strings.stockTitle}
        />
        {search && (
          <button
            type="button"
            className="search-clear-btn"
            onClick={() => onSearchChange('')}
            aria-label="Clear search"
          >
            <X size={16} />
          </button>
        )}
      </div>

      <div className="chip-scroll" role="tablist" aria-label={strings.stockTitle}>
        {chips.map((chip) => {
          const active = filter === chip.key;
          return (
            <button
              key={chip.key}
              type="button"
              role="tab"
              aria-selected={active}
              className={`filter-chip ${active ? 'active' : ''}`}
              onClick={() => onFilterChange(chip.key)}
            >
              <span>{chip.label}</span>
              {typeof chip.count === 'number' && (
                <span className="tabular-nums" style={{ opacity: active ? 0.95 : 0.75 }}>
                  ({formatNumberIN(chip.count, true)})
                </span>
              )}
            </button>
          );
        })}
      </div>

      {loading && !data ? (
        <SkeletonList variant="list" count={5} />
      ) : !loading && data && !hasSnapshot ? (
        <EmptySnapshotCard lang={lang} onRefresh={onRefresh} />
      ) : items.length === 0 && !loading ? (
        <div className="card" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
          {strings.noStockMatch}
        </div>
      ) : (
        <div className="list-stack">
          {items.map((item, idx) => {
            const expBadge = getExpiryBadge(item, lang);
            const subtitle = [item.company_name, item.unit_name, item.pack_size]
              .filter(Boolean)
              .join(' · ');
            return (
              <article
                key={`${item.batch_id ?? item.item_id ?? item.item_name}-${idx}`}
                className="item-card"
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
                    <h3 className="item-title">{item.item_name}</h3>
                    {subtitle && (
                      <div className="muted-label" style={{ marginTop: 2 }}>
                        {subtitle}
                      </div>
                    )}
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', alignItems: 'flex-end', gap: 4 }}>
                    {expBadge && (
                      <span className={`badge ${expBadge.className} tabular-nums`}>
                        {expBadge.label}
                      </span>
                    )}
                    {item.is_low_stock && (
                      <span className="badge badge-amber">{strings.lowStockLabel}</span>
                    )}
                  </div>
                </div>

                <div className="item-meta-grid">
                  <div>
                    <span className="meta-kv-label">{strings.batchLabel}</span>
                    <span className="meta-kv-val tabular-nums">
                      {item.batch_no || '—'}
                    </span>
                    <div className="muted-label tabular-nums" style={{ fontSize: '0.7rem' }}>
                      {strings.expiryLabel}: {item.expiry || '—'}
                    </div>
                  </div>
                  <div>
                    <span className="meta-kv-label">{strings.qtyLabel}</span>
                    <span className="meta-kv-val tabular-nums">
                      {formatNumberIN(item.qty, true)}
                    </span>
                    {typeof item.reorder_level === 'number' && item.reorder_level > 0 && (
                      <div className="muted-label tabular-nums" style={{ fontSize: '0.7rem' }}>
                        {strings.reorderLabel}: {formatNumberIN(item.reorder_level, true)}
                      </div>
                    )}
                  </div>
                  <div style={{ textAlign: 'right' }}>
                    <span className="meta-kv-label">{strings.mrpLabel}</span>
                    <span className="meta-kv-val tabular-nums">
                      {formatINR(item.mrp, { synced: true })}
                    </span>
                  </div>
                </div>
              </article>
            );
          })}
          {hasMore && onLoadMore && (
            <button
              type="button"
              className="btn btn-outline btn-full"
              onClick={onLoadMore}
              disabled={loadingMore}
            >
              {loadingMore ? strings.loadingMore : strings.loadMore}
            </button>
          )}
        </div>
      )}
    </>
  );
}
