import { useMemo, useState } from 'react';
import {
  AlertTriangle,
  BarChart3,
  FileText,
  MessageCircle,
  Package,
  RefreshCw,
  TrendingDown,
  TrendingUp,
} from 'lucide-react';
import type {
  DailySalesPoint,
  GstPeriod,
  Lang,
  ReportsResponse,
  ShopProfile,
} from '../types';
import { t } from '../i18n/translations';
import { logOwnerBillShare } from '../services/api';
import { sharePdfDocument } from '../utils/billShare';
import { formatINR, formatNumberIN } from '../utils/format';
import { generateGstSummaryPdf } from '../utils/gstPdf';
import {
  buildGstSummaryShareText,
  computeGstNetPayable,
  computeMonthPctChange,
  formatPctChange,
  getUnrecordedGstCounts,
} from '../utils/reports';
import { buildWhatsAppShareUrl } from '../utils/whatsapp';
import { SkeletonList } from '../components/SkeletonList';
import { EmptySnapshotCard, SyncStatusBar } from '../components/SyncStatusBar';

interface ReportsScreenProps {
  lang: Lang;
  token: string;
  shop?: ShopProfile | null;
  data: ReportsResponse | null;
  loading: boolean;
  fromCache: boolean;
  cachedAt: string | null;
  error: string | null;
  nowMs?: number;
  onRefresh: () => void;
}

function shortDateLabel(isoDate: string): string {
  const parts = isoDate.split('-');
  if (parts.length !== 3) return isoDate;
  return `${parts[2]}/${parts[1]}`;
}

export function ReportsScreen({
  lang,
  token,
  shop,
  data,
  loading,
  fromCache,
  cachedAt,
  error,
  nowMs,
  onRefresh,
}: ReportsScreenProps) {
  const strings = t(lang);
  const [selectedBarIdx, setSelectedBarIdx] = useState<number | null>(null);
  const [gstMonth, setGstMonth] = useState<'current_month' | 'last_month'>('current_month');
  const [pdfBusy, setPdfBusy] = useState(false);
  const [gstNotice, setGstNotice] = useState<{ kind: 'info' | 'error'; text: string } | null>(null);

  const syncedAt = data?.synced_at ?? data?.last_synced_at ?? null;
  const reports = data?.reports;
  const shopName = (data?.shop_name || shop?.name || '').trim();

  const dailySales: DailySalesPoint[] = reports?.daily_sales_30d || [];
  const hasAnyDailySales = dailySales.some((d) => Number(d.sales_total || 0) > 0 || Number(d.bills_count || 0) > 0);
  const maxSale = useMemo(
    () => Math.max(1, ...dailySales.map((d) => Math.max(0, Number(d.sales_total || 0)))),
    [dailySales]
  );

  const activeBarIdx =
    selectedBarIdx !== null && selectedBarIdx >= 0 && selectedBarIdx < dailySales.length
      ? selectedBarIdx
      : dailySales.length > 0
        ? dailySales.length - 1
        : null;
  const activeBar = activeBarIdx !== null ? dailySales[activeBarIdx] : null;

  const mc = reports?.month_comparison;
  const pctChange = mc
    ? mc.pct_change !== undefined && mc.pct_change !== null
      ? mc.pct_change
      : computeMonthPctChange(mc.current_month_sales, mc.last_month_sales)
    : null;
  const pctText = formatPctChange(pctChange);

  const topItems = (reports?.top_items_month || []).slice(0, 10);

  const activeGst: GstPeriod | null = reports?.gst_summary
    ? reports.gst_summary[gstMonth]
    : null;
  const outGst = activeGst?.output_gst || { cgst: 0, sgst: 0, igst: 0, total: 0 };
  const inGst = activeGst?.input_gst || { cgst: 0, sgst: 0, igst: 0, total: 0 };
  const netGst = activeGst?.net_payable || computeGstNetPayable(outGst, inGst);
  const unrec = getUnrecordedGstCounts(activeGst);

  const handleShareGstText = () => {
    if (!activeGst) return;
    const text = buildGstSummaryShareText(activeGst, shopName, lang);
    const url = buildWhatsAppShareUrl(text);
    void logOwnerBillShare(token, {
      bill_id: `gst_${gstMonth}`,
      bill_no: `GST ${activeGst.label || gstMonth}`,
      amount: Number(netGst.total || 0),
      share_type: 'gst_summary_share',
    });
    if (typeof window !== 'undefined') {
      window.open(url, '_blank', 'noopener,noreferrer');
    }
  };

  const handleShareGstPdf = async () => {
    if (!activeGst || pdfBusy) return;
    setPdfBusy(true);
    setGstNotice(null);
    try {
      const pdf = await generateGstSummaryPdf(
        activeGst,
        { ...shop, name: shopName || shop?.name },
        syncedAt
      );
      const outcome = await sharePdfDocument(
        pdf,
        `${shopName ? `${shopName} — ` : ''}GST Summary (${activeGst.label})`,
        'Share GST Summary PDF'
      );
      void logOwnerBillShare(token, {
        bill_id: `gst_${gstMonth}`,
        bill_no: `GST ${activeGst.label || gstMonth}`,
        amount: Number(netGst.total || 0),
        share_type: 'gst_summary_share',
      });
      if (outcome.kind === 'downloaded_fallback') {
        setGstNotice({ kind: 'info', text: strings.gstPdfFallback });
      }
    } catch {
      setGstNotice({ kind: 'error', text: strings.gstPdfError });
    } finally {
      setPdfBusy(false);
    }
  };

  // SVG bar chart geometry (pure SVG, zero heavy library)
  const svgW = 330;
  const svgH = 128;
  const padL = 6;
  const padR = 6;
  const padT = 10;
  const padB = 20;
  const plotW = svgW - padL - padR;
  const plotH = svgH - padT - padB;
  const slotW = dailySales.length > 0 ? plotW / dailySales.length : plotW;
  const barW = Math.max(4, slotW - 2.4);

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

      {loading && !data ? (
        <SkeletonList variant="home" />
      ) : !loading && data && !syncedAt && !reports?.has_data && !hasAnyDailySales ? (
        <EmptySnapshotCard lang={lang} onRefresh={onRefresh} />
      ) : (
        <>
          {/* 30-Day Daily Sales Bar Graph */}
          <div className="card">
            <div className="card-header-row">
              <h2 className="section-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <BarChart3 size={16} color="var(--teal-700)" />
                {strings.sales30dTitle}
              </h2>
            </div>

            {!hasAnyDailySales ? (
              <div className="muted-label" style={{ padding: '18px 4px', textAlign: 'center' }}>
                {strings.sales30dEmpty}
              </div>
            ) : (
              <div className="chart-wrap">
                <svg
                  viewBox={`0 0 ${svgW} ${svgH}`}
                  width="100%"
                  height="132"
                  role="img"
                  aria-label={strings.sales30dTitle}
                  style={{ display: 'block' }}
                >
                  {/* Baseline */}
                  <line
                    x1={padL}
                    y1={padT + plotH}
                    x2={svgW - padR}
                    y2={padT + plotH}
                    stroke="#cbd5e1"
                    strokeWidth="1"
                  />
                  {/* Mid guide */}
                  <line
                    x1={padL}
                    y1={padT + plotH / 2}
                    x2={svgW - padR}
                    y2={padT + plotH / 2}
                    stroke="#e2e8f0"
                    strokeWidth="0.7"
                    strokeDasharray="3 3"
                  />
                  {dailySales.map((pt, idx) => {
                    const val = Math.max(0, Number(pt.sales_total || 0));
                    const barH = val > 0 ? Math.max(3, (val / maxSale) * plotH) : 1.5;
                    const x = padL + idx * slotW + (slotW - barW) / 2;
                    const y = padT + plotH - barH;
                    const isSelected = idx === activeBarIdx;
                    return (
                      <g
                        key={pt.date}
                        onClick={() => setSelectedBarIdx(idx)}
                        style={{ cursor: 'pointer' }}
                      >
                        <rect
                          x={padL + idx * slotW}
                          y={0}
                          width={slotW}
                          height={svgH}
                          fill="transparent"
                        />
                        <rect
                          x={x}
                          y={y}
                          width={barW}
                          height={barH}
                          rx={2}
                          fill={
                            isSelected
                              ? '#0f766e'
                              : val > 0
                                ? '#5eead4'
                                : '#e2e8f0'
                          }
                        />
                        {(idx === 0 || idx === Math.floor(dailySales.length / 2) || idx === dailySales.length - 1) && (
                          <text
                            x={padL + idx * slotW + slotW / 2}
                            y={svgH - 4}
                            textAnchor={idx === 0 ? 'start' : idx === dailySales.length - 1 ? 'end' : 'middle'}
                            fontSize="8.5"
                            fill="#64748b"
                          >
                            {shortDateLabel(pt.date)}
                          </text>
                        )}
                      </g>
                    );
                  })}
                </svg>

                {activeBar ? (
                  <div className="chart-selected-box">
                    <div>
                      <strong className="tabular-nums">{activeBar.date}</strong>
                      <div className="muted-label tabular-nums">
                        {formatNumberIN(activeBar.bills_count, true)} {strings.billsCount}
                      </div>
                    </div>
                    <div
                      className="tabular-nums"
                      style={{ fontWeight: 800, fontSize: '1.05rem', color: 'var(--teal-800)' }}
                    >
                      {formatINR(activeBar.sales_total, { synced: true })}
                    </div>
                  </div>
                ) : (
                  <div className="muted-label" style={{ marginTop: 6, textAlign: 'center' }}>
                    {strings.sales30dTapHint}
                  </div>
                )}
              </div>
            )}
          </div>

          {/* Month Comparison Card */}
          <div className="card">
            <div className="card-header-row">
              <h2 className="section-title">{strings.monthComparisonTitle}</h2>
              <span
                className={`badge tabular-nums ${
                  pctChange === null
                    ? 'badge-slate'
                    : pctChange > 0
                      ? 'badge-green'
                      : pctChange < 0
                        ? 'badge-red'
                        : 'badge-slate'
                }`}
              >
                {pctChange !== null && pctChange > 0 && <TrendingUp size={12} />}
                {pctChange !== null && pctChange < 0 && <TrendingDown size={12} />}
                {pctText}
              </span>
            </div>

            <div className="metric-grid-2">
              <div style={{ padding: '10px', borderRadius: 10, background: 'var(--teal-50)' }}>
                <div className="muted-label" style={{ color: 'var(--teal-900)', fontWeight: 700 }}>
                  {mc?.current_month_label || strings.thisMonthLabel}
                </div>
                <div className="metric-amount tabular-nums" style={{ color: 'var(--teal-800)' }}>
                  {formatINR(mc?.current_month_sales ?? 0, { synced: Boolean(mc) })}
                </div>
                <div className="metric-sub tabular-nums">
                  {mc ? `${formatNumberIN(mc.current_month_bills, true)} ${strings.billsCount}` : '—'}
                </div>
              </div>

              <div style={{ padding: '10px', borderRadius: 10, background: 'var(--bg-muted)' }}>
                <div className="muted-label" style={{ fontWeight: 700 }}>
                  {mc?.last_month_label || strings.lastMonthLabel}
                </div>
                <div className="metric-amount tabular-nums">
                  {formatINR(mc?.last_month_sales ?? 0, { synced: Boolean(mc) })}
                </div>
                <div className="metric-sub tabular-nums">
                  {mc ? `${formatNumberIN(mc.last_month_bills, true)} ${strings.billsCount}` : '—'}
                </div>
              </div>
            </div>
          </div>

          {/* Top 10 Selling Items (This Month) */}
          <div className="card">
            <div className="card-header-row">
              <h2 className="section-title" style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Package size={16} color="var(--teal-700)" />
                {strings.topItemsMonthTitle}
              </h2>
            </div>

            {topItems.length === 0 ? (
              <div className="muted-label">{strings.noTopItemsMonth}</div>
            ) : (
              <div>
                {topItems.map((item, idx) => (
                  <div
                    key={`${item.item_id ?? item.item_name}-${idx}`}
                    style={{
                      display: 'flex',
                      alignItems: 'center',
                      justifyContent: 'space-between',
                      gap: 10,
                      padding: '8px 0',
                      borderBottom:
                        idx < topItems.length - 1 ? '1px solid var(--border)' : 'none',
                    }}
                  >
                    <div style={{ minWidth: 0, flex: 1 }}>
                      <div
                        style={{
                          fontWeight: 700,
                          fontSize: '0.86rem',
                          overflow: 'hidden',
                          textOverflow: 'ellipsis',
                          whiteSpace: 'nowrap',
                        }}
                      >
                        #{idx + 1} {item.item_name}
                      </div>
                      <div className="muted-label tabular-nums">
                        {strings.qtyUnit}: {formatNumberIN(item.qty, true)}
                      </div>
                    </div>
                    <div className="tabular-nums" style={{ fontWeight: 800, fontSize: '0.9rem' }}>
                      {formatINR(item.amount, { synced: true })}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          {/* GST Summary Card */}
          <div className="card">
            <div className="card-header-row">
              <h2 className="section-title">{strings.gstSummaryTitle}</h2>
              {activeGst?.label && (
                <span className="badge badge-teal tabular-nums">{activeGst.label}</span>
              )}
            </div>

            <div className="segmented" role="tablist" aria-label={strings.gstSummaryTitle} style={{ marginBottom: 10 }}>
              <button
                type="button"
                role="tab"
                aria-selected={gstMonth === 'current_month'}
                className={`segmented-btn ${gstMonth === 'current_month' ? 'active' : ''}`}
                onClick={() => setGstMonth('current_month')}
              >
                {reports?.gst_summary?.current_month?.label || strings.thisMonthLabel}
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={gstMonth === 'last_month'}
                className={`segmented-btn ${gstMonth === 'last_month' ? 'active' : ''}`}
                onClick={() => setGstMonth('last_month')}
              >
                {reports?.gst_summary?.last_month?.label || strings.lastMonthLabel}
              </button>
            </div>

            {!activeGst ? (
              <div className="muted-label">{strings.noReportsData}</div>
            ) : (
              <>
                <div className="gst-block-stack">
                  {(
                    [
                      { key: 'out', title: strings.gstOutputLabel, split: outGst, isNet: false },
                      { key: 'in', title: strings.gstInputLabel, split: inGst, isNet: false },
                      { key: 'net', title: strings.gstNetPayableLabel, split: netGst, isNet: true },
                    ] as const
                  ).map(({ key, title, split, isNet }) => (
                    <div key={key} className={`gst-block ${isNet ? 'net' : ''}`}>
                      <div className="gst-block-head">
                        <span className="gst-block-title">{title}</span>
                        <span className="gst-block-total tabular-nums">
                          {formatINR(split.total, { synced: true, decimals: 2 })}
                        </span>
                      </div>
                      <div className="gst-block-grid">
                        <div className="gst-split-cell">
                          <span className="gst-split-label">CGST</span>
                          <span className="gst-split-val tabular-nums">
                            {formatINR(split.cgst, { synced: true, decimals: 2 })}
                          </span>
                        </div>
                        <div className="gst-split-cell">
                          <span className="gst-split-label">SGST</span>
                          <span className="gst-split-val tabular-nums">
                            {formatINR(split.sgst, { synced: true, decimals: 2 })}
                          </span>
                        </div>
                        <div className="gst-split-cell" style={{ textAlign: 'right' }}>
                          <span className="gst-split-label">IGST</span>
                          <span className="gst-split-val tabular-nums">
                            {formatINR(split.igst, { synced: true, decimals: 2 })}
                          </span>
                        </div>
                      </div>
                    </div>
                  ))}
                </div>

                <div className="muted-label tabular-nums" style={{ marginTop: 8, display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                  <span>{strings.gstSalesBillsCount}: {formatNumberIN(activeGst.sales_bill_count, true)}</span>
                  <span>{strings.gstPurchaseBillsCount}: {formatNumberIN(activeGst.purchase_bill_count, true)}</span>
                </div>

                {unrec.hasAny && (
                  <div className="banner warn" role="note" style={{ marginTop: 10 }}>
                    <AlertTriangle size={16} style={{ flexShrink: 0, marginTop: 1 }} />
                    <span>
                      {strings.gstNotRecordedNote
                        .replace('{s}', String(unrec.sales))
                        .replace('{p}', String(unrec.purchases))}
                    </span>
                  </div>
                )}

                {gstNotice && (
                  <div
                    className={`banner ${gstNotice.kind === 'error' ? 'error' : 'teal'}`}
                    role="status"
                    style={{ marginTop: 10 }}
                  >
                    <span>{gstNotice.text}</span>
                  </div>
                )}

                <div style={{ marginTop: 12 }}>
                  <div className="muted-label" style={{ fontWeight: 700, marginBottom: 6 }}>
                    {strings.shareGstToCaTitle}
                  </div>
                  <div style={{ display: 'flex', gap: 8 }}>
                    <button
                      type="button"
                      className="btn btn-whatsapp"
                      style={{ flex: 1, minHeight: 44, fontSize: '0.84rem' }}
                      onClick={handleShareGstText}
                    >
                      <MessageCircle size={16} />
                      {strings.shareGstTextBtn}
                    </button>
                    <button
                      type="button"
                      className="btn btn-primary"
                      style={{ flex: 1, minHeight: 44, fontSize: '0.84rem' }}
                      onClick={() => void handleShareGstPdf()}
                      disabled={pdfBusy}
                    >
                      {pdfBusy ? <RefreshCw size={16} className="spin" /> : <FileText size={16} />}
                      {strings.shareGstPdfBtn}
                    </button>
                  </div>
                </div>
              </>
            )}
          </div>
        </>
      )}
    </>
  );
}
