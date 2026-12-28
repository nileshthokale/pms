import type { GstPeriod, GstSplit, Lang } from '../types';
import { formatINR } from './format';

export function computeMonthPctChange(
  currentSales: number | null | undefined,
  lastSales: number | null | undefined
): number | null {
  const curr = Number(currentSales ?? 0);
  const last = Number(lastSales ?? 0);
  if (!Number.isFinite(curr) || !Number.isFinite(last) || last <= 0) {
    return null;
  }
  return Math.round(((curr - last) / last) * 1000) / 10;
}

export function formatPctChange(pct: number | null | undefined): string {
  if (pct === null || pct === undefined || !Number.isFinite(pct)) {
    return '—';
  }
  const rounded = Math.round(pct * 10) / 10;
  if (rounded > 0) return `+${rounded.toFixed(1)}%`;
  if (rounded < 0) return `${rounded.toFixed(1)}%`;
  return '0.0%';
}

function round2(n: number): number {
  return Math.round((Number(n) || 0) * 100) / 100;
}

export function computeGstNetPayable(output: GstSplit, input: GstSplit): GstSplit {
  const cgst = round2((output?.cgst ?? 0) - (input?.cgst ?? 0));
  const sgst = round2((output?.sgst ?? 0) - (input?.sgst ?? 0));
  const igst = round2((output?.igst ?? 0) - (input?.igst ?? 0));
  const total = round2(cgst + sgst + igst);
  return { cgst, sgst, igst, total };
}

export function getUnrecordedGstCounts(period: GstPeriod | null | undefined): {
  sales: number;
  purchases: number;
  hasAny: boolean;
} {
  const sales = Math.max(0, Number(period?.sales_gst_not_recorded_count ?? 0));
  const purchases = Math.max(0, Number(period?.purchase_gst_not_recorded_count ?? 0));
  return { sales, purchases, hasAny: sales > 0 || purchases > 0 };
}

export function buildGstSummaryShareText(
  period: GstPeriod,
  shopName: string | null | undefined,
  lang: Lang
): string {
  const shop = String(shopName || '').trim();
  const lines: string[] = [];

  if (shop) lines.push(`*${shop}*`);
  lines.push(
    lang === 'mr'
      ? `*GST सारांश (${period.label})*`
      : `*GST Summary (${period.label})*`
  );
  lines.push('------------------------');

  const out = period.output_gst || { cgst: 0, sgst: 0, igst: 0, total: 0 };
  const inp = period.input_gst || { cgst: 0, sgst: 0, igst: 0, total: 0 };
  const net = period.net_payable || computeGstNetPayable(out, inp);

  const fmt = (v: number) => formatINR(v, { synced: true, decimals: 2 });

  lines.push(
    lang === 'mr'
      ? `*आउटपुट GST (विक्री — ${period.sales_bill_count} बिले):*`
      : `*Output GST (Sales — ${period.sales_bill_count} bills):*`
  );
  lines.push(`CGST: ${fmt(out.cgst)} | SGST: ${fmt(out.sgst)} | IGST: ${fmt(out.igst)}`);
  lines.push(`Total Output: *${fmt(out.total)}*`);
  lines.push('');

  lines.push(
    lang === 'mr'
      ? `*इनपुट GST (खरेदी — ${period.purchase_bill_count} बिले):*`
      : `*Input GST (Purchases — ${period.purchase_bill_count} bills):*`
  );
  lines.push(`CGST: ${fmt(inp.cgst)} | SGST: ${fmt(inp.sgst)} | IGST: ${fmt(inp.igst)}`);
  lines.push(`Total Input: *${fmt(inp.total)}*`);
  lines.push('');

  lines.push(
    lang === 'mr'
      ? '*निव्वळ देय GST (आउटपुट - इनपुट):*'
      : '*Net Payable GST (Output - Input):*'
  );
  lines.push(`CGST: ${fmt(net.cgst)} | SGST: ${fmt(net.sgst)} | IGST: ${fmt(net.igst)}`);
  lines.push(`*Net Payable: ${fmt(net.total)}*`);

  const unrec = getUnrecordedGstCounts(period);
  if (unrec.hasAny) {
    lines.push('');
    lines.push(
      lang === 'mr'
        ? `टीप: GST न नोंदलेली बिले: ${unrec.sales} विक्री / ${unrec.purchases} खरेदी (एकूणमध्ये समाविष्ट नाहीत)`
        : `Note: GST not recorded: ${unrec.sales} sales / ${unrec.purchases} purchase bills (excluded from totals)`
    );
  }

  return lines.join('\n');
}
