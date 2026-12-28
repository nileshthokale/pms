import type { GstPeriod, ShopProfile } from '../types';
import { formatAmountIN2 } from './billPdf';
import { computeGstNetPayable, getUnrecordedGstCounts } from './reports';

export interface GeneratedGstPdf {
  fileName: string;
  bytes: Uint8Array;
  base64: string;
}

const TEAL_DARK: [number, number, number] = [15, 118, 110];
const TEAL_SOFT: [number, number, number] = [240, 253, 250];
const TEAL_INK: [number, number, number] = [17, 94, 89];
const AMBER_BG: [number, number, number] = [255, 251, 235];
const AMBER_BORDER: [number, number, number] = [253, 230, 138];
const AMBER_TEXT: [number, number, number] = [180, 83, 9];
const INK: [number, number, number] = [15, 23, 42];
const MUTED: [number, number, number] = [71, 85, 105];
const BORDER: [number, number, number] = [203, 213, 225];
const WHITE: [number, number, number] = [255, 255, 255];

export function sanitizeGstFileName(label: string): string {
  const cleaned = String(label || 'summary')
    .trim()
    .replace(/[\\/:*?"<>|\s]+/g, '-')
    .replace(/-+/g, '-')
    .replace(/^-|-$/g, '');
  return `GST-Summary-${cleaned || 'month'}.pdf`;
}

function uint8ToBase64(bytes: Uint8Array): string {
  const chars = new Array<string>(bytes.length);
  for (let i = 0; i < bytes.length; i += 1) {
    chars[i] = String.fromCharCode(bytes[i]);
  }
  const binary = chars.join('');
  if (typeof btoa === 'function') {
    return btoa(binary);
  }
  return Buffer.from(bytes).toString('base64');
}

function fmtSigned(value: number): string {
  const num = Number(value || 0);
  const abs = formatAmountIN2(num);
  return num < -0.005 ? `-Rs ${abs}` : `Rs ${abs}`;
}

export async function generateGstSummaryPdf(
  period: GstPeriod,
  shop?: ShopProfile | null,
  syncedAt?: string | null
): Promise<GeneratedGstPdf> {
  const { jsPDF } = await import('jspdf');
  const doc = new jsPDF({
    orientation: 'portrait',
    unit: 'mm',
    format: 'a4',
    compress: true,
  });

  const pageW = 210;
  const margin = 16;
  const contentW = pageW - margin * 2;
  let y = 16;

  // Header band
  doc.setFillColor(TEAL_DARK[0], TEAL_DARK[1], TEAL_DARK[2]);
  doc.rect(margin, y, contentW, 24, 'F');
  doc.setTextColor(WHITE[0], WHITE[1], WHITE[2]);
  doc.setFont('helvetica', 'bold');
  doc.setFontSize(14);
  doc.text((shop?.name || '').trim() || 'GST Summary', margin + 5, y + 9);
  doc.setFont('helvetica', 'normal');
  doc.setFontSize(9.5);
  const metaParts: string[] = [];
  if (shop?.gstin?.trim()) metaParts.push(`GSTIN: ${shop.gstin.trim()}`);
  if (shop?.address?.trim()) metaParts.push(shop.address.trim());
  if (metaParts.length > 0) {
    doc.text(metaParts.join('  |  '), margin + 5, y + 15.5, {
      maxWidth: contentW - 10,
    });
  }
  doc.setFont('helvetica', 'bold');
  doc.setFontSize(10);
  doc.text(`Period: ${period.label}`, pageW - margin - 5, y + 9, { align: 'right' });
  y += 32;

  // Title
  doc.setTextColor(INK[0], INK[1], INK[2]);
  doc.setFont('helvetica', 'bold');
  doc.setFontSize(12);
  doc.text(`GST Summary Report — ${period.label}`, margin, y);
  y += 6;
  doc.setFont('helvetica', 'normal');
  doc.setFontSize(8.5);
  doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
  doc.text(
    `Sales Bills: ${period.sales_bill_count}   |   Purchase Bills: ${period.purchase_bill_count}${
      syncedAt ? `   |   Last Synced: ${syncedAt}` : ''
    }`,
    margin,
    y
  );
  y += 8;

  // Table header
  const colX = [margin, margin + 58, margin + 94, margin + 128, margin + contentW];
  doc.setFillColor(TEAL_SOFT[0], TEAL_SOFT[1], TEAL_SOFT[2]);
  doc.rect(margin, y, contentW, 9, 'F');
  doc.setDrawColor(TEAL_DARK[0], TEAL_DARK[1], TEAL_DARK[2]);
  doc.setLineWidth(0.35);
  doc.line(margin, y, margin + contentW, y);
  doc.line(margin, y + 9, margin + contentW, y + 9);

  doc.setFont('helvetica', 'bold');
  doc.setFontSize(9);
  doc.setTextColor(TEAL_INK[0], TEAL_INK[1], TEAL_INK[2]);
  doc.text('Particulars', colX[0] + 3, y + 6);
  doc.text('CGST', colX[1] + 22, y + 6, { align: 'right' });
  doc.text('SGST', colX[2] + 22, y + 6, { align: 'right' });
  doc.text('IGST', colX[3] + 22, y + 6, { align: 'right' });
  doc.text('Total', colX[4] - 3, y + 6, { align: 'right' });
  y += 9;

  const out = period.output_gst || { cgst: 0, sgst: 0, igst: 0, total: 0 };
  const inp = period.input_gst || { cgst: 0, sgst: 0, igst: 0, total: 0 };
  const net = period.net_payable || computeGstNetPayable(out, inp);

  const rows: Array<{ label: string; data: typeof out; highlight?: boolean }> = [
    { label: 'Output GST (Sales)', data: out },
    { label: 'Input GST (Purchases)', data: inp },
    { label: 'Net Payable (Output - Input)', data: net, highlight: true },
  ];

  rows.forEach((row) => {
    const rowH = row.highlight ? 11 : 10;
    if (row.highlight) {
      doc.setFillColor(TEAL_SOFT[0], TEAL_SOFT[1], TEAL_SOFT[2]);
      doc.rect(margin, y, contentW, rowH, 'F');
    }
    doc.setDrawColor(BORDER[0], BORDER[1], BORDER[2]);
    doc.setLineWidth(0.2);
    doc.line(margin, y + rowH, margin + contentW, y + rowH);

    doc.setFont('helvetica', row.highlight ? 'bold' : 'normal');
    doc.setFontSize(row.highlight ? 9.5 : 9);
    doc.setTextColor(
      row.highlight ? TEAL_INK[0] : INK[0],
      row.highlight ? TEAL_INK[1] : INK[1],
      row.highlight ? TEAL_INK[2] : INK[2]
    );
    const ty = y + (row.highlight ? 7 : 6.4);
    doc.text(row.label, colX[0] + 3, ty);
    doc.text(fmtSigned(row.data.cgst), colX[1] + 22, ty, { align: 'right' });
    doc.text(fmtSigned(row.data.sgst), colX[2] + 22, ty, { align: 'right' });
    doc.text(fmtSigned(row.data.igst), colX[3] + 22, ty, { align: 'right' });
    doc.text(fmtSigned(row.data.total), colX[4] - 3, ty, { align: 'right' });
    y += rowH;
  });

  const unrec = getUnrecordedGstCounts(period);
  if (unrec.hasAny) {
    y += 8;
    doc.setFillColor(AMBER_BG[0], AMBER_BG[1], AMBER_BG[2]);
    doc.setDrawColor(AMBER_BORDER[0], AMBER_BORDER[1], AMBER_BORDER[2]);
    doc.setLineWidth(0.3);
    doc.rect(margin, y, contentW, 14, 'FD');
    doc.setTextColor(AMBER_TEXT[0], AMBER_TEXT[1], AMBER_TEXT[2]);
    doc.setFont('helvetica', 'bold');
    doc.setFontSize(9);
    doc.text(
      `GST not recorded: ${unrec.sales} sales / ${unrec.purchases} purchase bills`,
      margin + 4,
      y + 6
    );
    doc.setFont('helvetica', 'normal');
    doc.setFontSize(8);
    doc.text(
      'These legacy bills have no recorded GST breakup and are excluded from the totals above.',
      margin + 4,
      y + 10.8
    );
    y += 18;
  }

  // Footer
  doc.setFont('helvetica', 'normal');
  doc.setFontSize(8);
  doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
  doc.text(
    'Generated from PMS Owner mobile app (last synced snapshot). Please verify against filing books before submission.',
    margin,
    280
  );

  const bytes = new Uint8Array(doc.output('arraybuffer'));
  return {
    fileName: sanitizeGstFileName(period.label),
    bytes,
    base64: uint8ToBase64(bytes),
  };
}
