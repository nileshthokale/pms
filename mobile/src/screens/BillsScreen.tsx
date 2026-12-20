import { useEffect, useState } from 'react';
import { Download, FileText, MessageCircle, RefreshCw, Search, X } from 'lucide-react';
import type {
  BillDetailResponse,
  BillsResponse,
  BillSummary,
  Lang,
  ShopProfile,
} from '../types';
import { t } from '../i18n/translations';
import { getOwnerBillDetail, logOwnerBillShare } from '../services/api';
import { generateBillPdf } from '../utils/billPdf';
import { downloadBillPdf, shareBillPdf } from '../utils/billShare';
import { formatINR, formatNumberIN } from '../utils/format';
import { buildBillWhatsAppText, buildWhatsAppShareUrl } from '../utils/whatsapp';
import { SkeletonList } from '../components/SkeletonList';
import { EmptySnapshotCard, SyncStatusBar } from '../components/SyncStatusBar';

interface BillsScreenProps {
  lang: Lang;
  token: string;
  shop?: ShopProfile | null;
  search: string;
  onSearchChange: (q: string) => void;
  saleType: 'all' | 'Cash' | 'Credit';
  onSaleTypeChange: (type: 'all' | 'Cash' | 'Credit') => void;
  data: BillsResponse | null;
  loading: boolean;
  loadingMore?: boolean;
  hasMore?: boolean;
  onLoadMore?: () => void;
  fromCache: boolean;
  cachedAt: string | null;
  error: string | null;
  nowMs?: number;
  onRefresh: () => void;
  onAuthError: (err: unknown) => void;
}

export function BillsScreen({
  lang,
  token,
  shop,
  search,
  onSearchChange,
  saleType,
  onSaleTypeChange,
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
  onAuthError,
}: BillsScreenProps) {
  const strings = t(lang);
  const hasSnapshot = Boolean(data?.has_snapshot);

  const [selectedBill, setSelectedBill] = useState<BillSummary | null>(null);
  const [billDetailRes, setBillDetailRes] = useState<BillDetailResponse | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [pdfBusy, setPdfBusy] = useState<'share' | 'download' | null>(null);
  const [pdfNotice, setPdfNotice] = useState<{ kind: 'info' | 'error'; text: string } | null>(null);

  useEffect(() => {
    setPdfBusy(null);
    setPdfNotice(null);
    if (!selectedBill) {
      setBillDetailRes(null);
      setDetailError(null);
      return;
    }

    let cancelled = false;
    setDetailLoading(true);
    setDetailError(null);

    getOwnerBillDetail(token, selectedBill.id)
      .then((res) => {
        if (!cancelled) {
          setBillDetailRes(res.data);
        }
      })
      .catch((err) => {
        if (cancelled) return;
        onAuthError(err);
        if (err instanceof Error) {
          setDetailError(err.message);
        } else {
          setDetailError(strings.loadErrorTitle);
        }
      })
      .finally(() => {
        if (!cancelled) setDetailLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [selectedBill, token, onAuthError, strings.loadErrorTitle]);

  const bills = data?.bills || [];
  const filterOptions: Array<{ key: 'all' | 'Cash' | 'Credit'; label: string }> = [
    { key: 'all', label: strings.filterAll },
    { key: 'Cash', label: strings.filterCash },
    { key: 'Credit', label: strings.filterCredit },
  ];

  const activeBill = billDetailRes?.bill;
  const activeShop = billDetailRes?.shop || shop;
  const whatsappText = activeBill
    ? buildBillWhatsAppText(activeBill, activeShop)
    : '';
  const whatsappUrl = whatsappText ? buildWhatsAppShareUrl(whatsappText) : '#';

  const handleSharePdf = async () => {
    if (!activeBill || pdfBusy) return;
    setPdfBusy('share');
    setPdfNotice(null);
    try {
      const pdf = await generateBillPdf(activeBill, activeShop);
      const outcome = await shareBillPdf(pdf, activeBill, activeShop);
      void logOwnerBillShare(token, {
        bill_id: activeBill.id,
        bill_no: activeBill.bill_no,
        amount: Number(activeBill.net_amount ?? activeBill.total_amount ?? 0),
        share_type: 'pdf_share',
      });
      if (outcome.kind === 'downloaded_fallback') {
        setPdfNotice({ kind: 'info', text: strings.pdfDownloadFallback });
      }
    } catch {
      setPdfNotice({ kind: 'error', text: strings.pdfError });
    } finally {
      setPdfBusy(null);
    }
  };

  const handleDownloadPdf = async () => {
    if (!activeBill || pdfBusy) return;
    setPdfBusy('download');
    setPdfNotice(null);
    try {
      const pdf = await generateBillPdf(activeBill, activeShop);
      const outcome = await downloadBillPdf(pdf);
      void logOwnerBillShare(token, {
        bill_id: activeBill.id,
        bill_no: activeBill.bill_no,
        amount: Number(activeBill.net_amount ?? activeBill.total_amount ?? 0),
        share_type: 'pdf_download',
      });
      if (outcome.kind === 'downloaded') {
        setPdfNotice({ kind: 'info', text: `${strings.pdfDownloaded} (${pdf.fileName})` });
      } else if (outcome.kind === 'saved_native') {
        setPdfNotice({
          kind: 'info',
          text: `${strings.pdfSavedNative} (${outcome.detail || pdf.fileName})`,
        });
      }
    } catch {
      setPdfNotice({ kind: 'error', text: strings.pdfError });
    } finally {
      setPdfBusy(null);
    }
  };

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
          placeholder={strings.billsSearchPlaceholder}
          value={search}
          onChange={(e) => onSearchChange(e.target.value)}
          aria-label={strings.billsTitle}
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

      <div
        style={{
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 8,
        }}
      >
        <div className="chip-scroll" role="tablist" aria-label={strings.billsTitle}>
          {filterOptions.map((opt) => {
            const active = saleType === opt.key;
            return (
              <button
                key={opt.key}
                type="button"
                role="tab"
                aria-selected={active}
                className={`filter-chip ${active ? 'active' : ''}`}
                onClick={() => onSaleTypeChange(opt.key)}
              >
                {opt.label}
              </button>
            );
          })}
        </div>
        <span className="muted-label tabular-nums" style={{ flexShrink: 0 }}>
          {strings.billsSubtitle90d} · {formatNumberIN(data?.total ?? bills.length, hasSnapshot)}
        </span>
      </div>

      {loading && !data ? (
        <SkeletonList variant="list" count={5} />
      ) : !loading && data && !hasSnapshot ? (
        <EmptySnapshotCard lang={lang} onRefresh={onRefresh} />
      ) : bills.length === 0 && !loading ? (
        <div className="card" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
          {strings.noBillsMatch}
        </div>
      ) : (
        <div className="list-stack">
          {bills.map((bill) => {
            const party =
              bill.patient_name || bill.customer_name || strings.walkInCustomer;
            const isCredit =
              (bill.sale_type || '').toLowerCase() === 'credit';
            return (
              <button
                key={String(bill.id)}
                type="button"
                className="item-card-btn"
                onClick={() => setSelectedBill(bill)}
              >
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'flex-start',
                    justifyContent: 'space-between',
                    gap: 10,
                  }}
                >
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                      <span className="item-title tabular-nums">
                        #{bill.bill_no}
                      </span>
                      <span
                        className={`badge ${
                          isCredit ? 'badge-amber' : 'badge-green'
                        }`}
                      >
                        {isCredit ? strings.creditPill : strings.cashPill}
                      </span>
                    </div>
                    <div
                      style={{
                        marginTop: 4,
                        fontWeight: 600,
                        fontSize: '0.88rem',
                        color: 'var(--text-primary)',
                        overflow: 'hidden',
                        textOverflow: 'ellipsis',
                        whiteSpace: 'nowrap',
                      }}
                    >
                      {party}
                    </div>
                    <div className="muted-label tabular-nums" style={{ marginTop: 2 }}>
                      {[bill.sale_date, bill.sale_time].filter(Boolean).join(' · ')}
                      {typeof bill.items_count === 'number'
                        ? ` · ${bill.items_count} ${strings.itemsCount}`
                        : ''}
                    </div>
                  </div>
                  <div
                    className="tabular-nums"
                    style={{
                      fontWeight: 800,
                      fontSize: '1.05rem',
                      color: 'var(--text-primary)',
                    }}
                  >
                    {formatINR(bill.net_amount ?? bill.total_amount, {
                      synced: true,
                    })}
                  </div>
                </div>
              </button>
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

      {/* Bill Detail Sheet */}
      {selectedBill && (
        <div
          className="sheet-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={strings.billDetailTitle}
          onTouchStart={(e) => e.stopPropagation()}
          onTouchMove={(e) => e.stopPropagation()}
          onTouchEnd={(e) => e.stopPropagation()}
          onClick={(e) => {
            if (e.target === e.currentTarget) setSelectedBill(null);
          }}
        >
          <div className="sheet-panel">
            <div className="sheet-header">
              <div>
                <div style={{ fontWeight: 800, fontSize: '1rem' }} className="tabular-nums">
                  {strings.billDetailTitle} #{selectedBill.bill_no}
                </div>
                <div className="muted-label tabular-nums">
                  {[selectedBill.sale_date, selectedBill.sale_time]
                    .filter(Boolean)
                    .join(' · ')}
                </div>
              </div>
              <button
                type="button"
                className="icon-btn-plain"
                onClick={() => setSelectedBill(null)}
                aria-label={strings.close}
              >
                <X size={20} />
              </button>
            </div>

            <div className="sheet-body">
              {detailLoading ? (
                <div className="card" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
                  {strings.loadingBill}
                </div>
              ) : detailError ? (
                <div className="banner error">{detailError}</div>
              ) : activeBill ? (
                <>
                  <div className="card">
                    <div className="kv-row">
                      <span className="kv-key">{strings.patientCustomerLabel}</span>
                      <span className="kv-val">
                        {activeBill.patient_name ||
                          activeBill.customer_name ||
                          strings.walkInCustomer}
                      </span>
                    </div>
                    {activeBill.doctor_name && (
                      <div className="kv-row">
                        <span className="kv-key">{strings.doctorLabel}</span>
                        <span className="kv-val">{activeBill.doctor_name}</span>
                      </div>
                    )}
                    <div className="kv-row">
                      <span className="kv-key">{strings.billsTitle}</span>
                      <span className="kv-val">
                        <span
                          className={`badge ${
                            (activeBill.sale_type || '').toLowerCase() === 'credit'
                              ? 'badge-amber'
                              : 'badge-green'
                          }`}
                        >
                          {activeBill.sale_type || strings.cashPill}
                        </span>
                      </span>
                    </div>
                  </div>

                  <div className="card" style={{ padding: '8px 10px', overflowX: 'auto' }}>
                    <table className="ledger-table">
                      <thead>
                        <tr>
                          <th>#</th>
                          <th>{strings.itemsCount}</th>
                          <th className="text-right">{strings.qtyLabel}</th>
                          <th className="text-right">{strings.mrpLabel}</th>
                          <th className="text-right">{strings.netAmountLabel}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {(activeBill.items || []).map((item, idx) => (
                          <tr key={`${item.item_name}-${idx}`}>
                            <td className="tabular-nums">{idx + 1}</td>
                            <td>
                              <div style={{ fontWeight: 700 }}>{item.item_name}</div>
                              {(item.batch_no || item.expiry) && (
                                <div className="muted-label tabular-nums" style={{ fontSize: '0.7rem' }}>
                                  {[
                                    item.batch_no ? `B:${item.batch_no}` : '',
                                    item.expiry ? `E:${item.expiry}` : '',
                                  ]
                                    .filter(Boolean)
                                    .join(' · ')}
                                </div>
                              )}
                            </td>
                            <td className="text-right tabular-nums">
                              {formatNumberIN(item.qty, true)}
                            </td>
                            <td className="text-right tabular-nums">
                              {formatINR(item.mrp, { synced: true })}
                            </td>
                            <td className="text-right tabular-nums" style={{ fontWeight: 700 }}>
                              {formatINR(item.amount, { synced: true })}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>

                  <div className="card">
                    <div className="kv-row">
                      <span className="kv-key">{strings.subTotalLabel}</span>
                      <span className="kv-val tabular-nums">
                        {formatINR(activeBill.total_amount, { synced: true })}
                      </span>
                    </div>
                    <div className="kv-row">
                      <span className="kv-key">{strings.discountLabel}</span>
                      <span className="kv-val tabular-nums">
                        {formatINR(activeBill.discount ?? 0, { synced: true })}
                      </span>
                    </div>
                    <div className="kv-row">
                      <span className="kv-key">{strings.roundOffLabel}</span>
                      <span className="kv-val tabular-nums">
                        {formatINR(activeBill.round_off ?? 0, {
                          synced: true,
                          showSign: true,
                        })}
                      </span>
                    </div>
                    <div className="kv-row">
                      <span className="kv-key" style={{ color: 'var(--text-primary)' }}>
                        {strings.netAmountLabel}
                      </span>
                      <span
                        className="kv-val tabular-nums"
                        style={{ fontSize: '1.15rem', color: 'var(--teal-800)' }}
                      >
                        {formatINR(activeBill.net_amount ?? activeBill.total_amount, {
                          synced: true,
                        })}
                      </span>
                    </div>
                    {typeof activeBill.paid_amount === 'number' && (
                      <div className="kv-row">
                        <span className="kv-key">{strings.paidAmountLabel}</span>
                        <span className="kv-val tabular-nums">
                          {formatINR(activeBill.paid_amount, { synced: true })}
                        </span>
                      </div>
                    )}
                  </div>

                  {pdfNotice && (
                    <div
                      className={`banner ${pdfNotice.kind === 'error' ? 'error' : 'teal'}`}
                      role="status"
                    >
                      <span>{pdfNotice.text}</span>
                    </div>
                  )}

                  <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
                    <button
                      type="button"
                      className="btn btn-primary btn-full"
                      onClick={() => void handleSharePdf()}
                      disabled={pdfBusy !== null}
                    >
                      {pdfBusy === 'share' ? (
                        <RefreshCw size={18} className="spin" />
                      ) : (
                        <FileText size={18} />
                      )}
                      {pdfBusy === 'share' ? strings.generatingPdf : strings.shareBillPdf}
                    </button>

                    <div style={{ display: 'flex', gap: 8 }}>
                      <button
                        type="button"
                        className="btn btn-outline"
                        style={{ flex: 1 }}
                        onClick={() => void handleDownloadPdf()}
                        disabled={pdfBusy !== null}
                      >
                        {pdfBusy === 'download' ? (
                          <RefreshCw size={16} className="spin" />
                        ) : (
                          <Download size={16} />
                        )}
                        {strings.downloadPdf}
                      </button>

                      <a
                        href={whatsappUrl}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="btn btn-outline"
                        style={{ flex: 1, textDecoration: 'none' }}
                        onClick={() => {
                          if (!activeBill) return;
                          void logOwnerBillShare(token, {
                            bill_id: activeBill.id,
                            bill_no: activeBill.bill_no,
                            amount: Number(activeBill.net_amount ?? activeBill.total_amount ?? 0),
                            share_type: 'whatsapp_text',
                          });
                        }}
                      >
                        <MessageCircle size={16} />
                        {strings.shareAsText}
                      </a>
                    </div>
                  </div>
                </>
              ) : null}
            </div>
          </div>
        </div>
      )}
    </>
  );
}
