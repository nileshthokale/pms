import type { jsPDF as JsPDFInstance } from 'jspdf';
import type { BillDetail, BillLineItem, GstSlabBreakup, ShopProfile } from '../types';

export interface GeneratedBillPdf {
  fileName: string;
  bytes: Uint8Array;
  base64: string;
  pageCount: number;
  hasRateColumn: boolean;
  hasGstBreakup: boolean;
  hasOverlap: boolean;
  totalsPage: number;
  itemPlacements: Array<{ page: number; topMm: number; bottomMm: number; itemName: string }>;
}

// A5 portrait (148 x 210 mm) — crisp for WhatsApp mobile viewing & print
const PAGE_W = 148;
const PAGE_H = 210;
const MARGIN_L = 9;
const MARGIN_R = 9;
const MARGIN_TOP = 8;
const MARGIN_BOTTOM = 8;
const CONTENT_W = PAGE_W - MARGIN_L - MARGIN_R; // 130 mm
const PT_TO_MM = 25.4 / 72;

// Pharmacy palette: white + deep teal, zero gradients/photos
const TEAL_DARK: [number, number, number] = [15, 118, 110]; // #0F766E
const TEAL_SOFT: [number, number, number] = [240, 253, 250]; // #F0FDFA
const TEAL_SUB: [number, number, number] = [204, 251, 241]; // #CCFBF1
const TEAL_INK: [number, number, number] = [17, 94, 89]; // #115E59
const INK: [number, number, number] = [15, 23, 42]; // #0F172A
const MUTED: [number, number, number] = [71, 85, 105]; // #475569
const BORDER: [number, number, number] = [203, 213, 225]; // #CBD5E1
const ROW_ALT: [number, number, number] = [248, 250, 252]; // #F8FAFC
const WHITE: [number, number, number] = [255, 255, 255];

const inr2Formatter = new Intl.NumberFormat('en-IN', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

const qtyFormatter = new Intl.NumberFormat('en-IN', {
  maximumFractionDigits: 2,
});

export function sanitizeBillFileName(billNo: string | null | undefined): string {
  const cleaned = String(billNo || '')
    .trim()
    .replace(/[\\/:*?"<>|\s]+/g, '-')
    .replace(/-+/g, '-')
    .replace(/^-|-$/g, '');
  return `Bill-${cleaned || 'receipt'}.pdf`;
}

export function formatAmountIN2(value: number | null | undefined): string {
  const num = Number(value ?? 0);
  if (!Number.isFinite(num)) return '0.00';
  return inr2Formatter.format(Math.abs(num));
}

export function formatBillExpiry(value?: string): string {
  const text = String(value || '').trim();
  if (!text) return '';
  const iso = /^(\d{4})-(\d{2})-(\d{2})$/.exec(text);
  if (iso) {
    return `${iso[3]}/${iso[2]}/${iso[1]}`;
  }
  const mmYy = /^(\d{1,2})\/(\d{2,4})$/.exec(text);
  if (mmYy) {
    let year = Number(mmYy[2]);
    if (year < 100) year += 2000;
    return `${mmYy[1].padStart(2, '0')}/${year}`;
  }
  return text;
}

const ONES = [
  '', 'One', 'Two', 'Three', 'Four', 'Five', 'Six', 'Seven', 'Eight', 'Nine',
  'Ten', 'Eleven', 'Twelve', 'Thirteen', 'Fourteen', 'Fifteen', 'Sixteen',
  'Seventeen', 'Eighteen', 'Nineteen',
];
const TENS = [
  '', '', 'Twenty', 'Thirty', 'Forty', 'Fifty', 'Sixty', 'Seventy', 'Eighty', 'Ninety',
];

function twoDigitWords(n: number): string {
  if (n < 20) return ONES[n];
  const t = Math.floor(n / 10);
  const o = n % 10;
  return o ? `${TENS[t]} ${ONES[o]}` : TENS[t];
}

function threeDigitWords(n: number): string {
  const h = Math.floor(n / 100);
  const rest = n % 100;
  if (h && rest) return `${ONES[h]} Hundred ${twoDigitWords(rest)}`;
  if (h) return `${ONES[h]} Hundred`;
  return twoDigitWords(rest);
}

export function amountToIndianWords(amount: number | null | undefined): string {
  const raw = Number(amount ?? 0);
  if (!Number.isFinite(raw)) return 'Rupees Zero Only';
  const negative = raw < -0.005;
  const totalPaise = Math.round(Math.abs(raw) * 100);
  const rupees = Math.floor(totalPaise / 100);
  const paise = totalPaise % 100;

  let rupeePart = '';
  if (rupees === 0) {
    rupeePart = 'Zero';
  } else {
    let rem = rupees;
    const parts: string[] = [];
    const crore = Math.floor(rem / 10000000);
    if (crore > 0) {
      parts.push(`${threeDigitWords(crore % 100)} Crore`);
      rem %= 10000000;
    }
    const lakh = Math.floor(rem / 100000);
    if (lakh > 0) {
      parts.push(`${twoDigitWords(lakh)} Lakh`);
      rem %= 100000;
    }
    const thousand = Math.floor(rem / 1000);
    if (thousand > 0) {
      parts.push(`${twoDigitWords(thousand)} Thousand`);
      rem %= 1000;
    }
    if (rem > 0) {
      parts.push(threeDigitWords(rem));
    }
    rupeePart = parts.join(' ').trim();
  }

  const prefix = negative ? 'Minus ' : '';
  if (paise > 0) {
    return `${prefix}Rupees ${rupeePart} and ${twoDigitWords(paise)} Paise Only`;
  }
  return `${prefix}Rupees ${rupeePart} Only`;
}

interface ColSpec {
  key: 'idx' | 'item' | 'batch' | 'exp' | 'qty' | 'mrp' | 'rate' | 'amount';
  label: string;
  width: number;
  align: 'left' | 'right' | 'center';
}

function getColumns(includeRate: boolean): ColSpec[] {
  if (includeRate) {
    return [
      { key: 'idx', label: '#', width: 5.5, align: 'center' },
      { key: 'item', label: 'Medicine', width: 39, align: 'left' },
      { key: 'batch', label: 'Batch', width: 15.5, align: 'left' },
      { key: 'exp', label: 'Exp', width: 16, align: 'left' },
      { key: 'qty', label: 'Qty', width: 9, align: 'right' },
      { key: 'mrp', label: 'MRP', width: 13.5, align: 'right' },
      { key: 'rate', label: 'Rate', width: 13.5, align: 'right' },
      { key: 'amount', label: 'Amount', width: 18, align: 'right' },
    ]; // sum = 130 mm
  }
  return [
    { key: 'idx', label: '#', width: 6.5, align: 'center' },
    { key: 'item', label: 'Medicine', width: 46, align: 'left' },
    { key: 'batch', label: 'Batch', width: 18.5, align: 'left' },
    { key: 'exp', label: 'Exp', width: 16.5, align: 'left' },
    { key: 'qty', label: 'Qty', width: 9.5, align: 'right' },
    { key: 'mrp', label: 'MRP', width: 15, align: 'right' },
    { key: 'amount', label: 'Amount', width: 18, align: 'right' },
  ]; // sum = 130 mm
}

/**
 * Draw a crisp vector Rupee symbol (₹) proportional to fontSizePt so every PDF
 * viewer shows ₹ cleanly without bundling a multi-hundred-KB TTF font.
 */
function drawRupeeSymbol(
  doc: JsPDFInstance,
  x: number,
  baselineY: number,
  fontSizePt: number,
  color: [number, number, number],
  bold = false
): number {
  const h = fontSizePt * PT_TO_MM * 0.72;
  const w = h * 0.62;
  const topY = baselineY - h;
  const stroke = Math.max(0.16, h * (bold ? 0.145 : 0.105));

  doc.setDrawColor(color[0], color[1], color[2]);
  doc.setLineWidth(stroke);

  // Two top horizontal bars
  doc.line(x, topY + stroke * 0.4, x + w, topY + stroke * 0.4);
  doc.line(x, topY + h * 0.28, x + w, topY + h * 0.28);

  // Bowl curve (right-bulging loop from top bar to middle)
  const midY = topY + h * 0.56;
  const ctrlX = x + w * 0.92;
  doc.lines(
    [
      [w * 0.52, 0],
      [w * 0.22, h * 0.08],
      [w * 0.04, h * 0.22],
      [-w * 0.06, h * 0.18],
      [-w * 0.24, h * 0.08],
      [-w * 0.46, 0],
    ],
    x,
    topY + stroke * 0.4
  );

  // Diagonal leg from end of bowl bottom-left to bottom-right
  doc.line(x + w * 0.08, midY + stroke * 0.25, ctrlX * 0.0 + x + w * 0.74, baselineY);
  return w + h * 0.16;
}

function drawRightCurrency(
  doc: JsPDFInstance,
  value: number,
  rightX: number,
  baselineY: number,
  fontSizePt: number,
  color: [number, number, number],
  options: { bold?: boolean; showSign?: boolean; withRupee?: boolean } = {}
): void {
  const { bold = false, showSign = false, withRupee = true } = options;
  doc.setFont('helvetica', bold ? 'bold' : 'normal');
  doc.setFontSize(fontSizePt);
  doc.setTextColor(color[0], color[1], color[2]);

  const numText = formatAmountIN2(value);
  const sign = value < -0.005 ? '-' : showSign && value > 0.005 ? '+' : '';
  const numW = doc.getTextWidth(numText);
  doc.text(numText, rightX, baselineY, { align: 'right' });

  let cursorX = rightX - numW;
  if (withRupee) {
    const glyphW = fontSizePt * PT_TO_MM * 0.72 * 0.62 + fontSizePt * PT_TO_MM * 0.72 * 0.18;
    cursorX -= glyphW;
    drawRupeeSymbol(doc, cursorX, baselineY, fontSizePt, color, bold);
  }
  if (sign) {
    doc.setFont('helvetica', bold ? 'bold' : 'normal');
    doc.setFontSize(fontSizePt);
    doc.text(sign, cursorX - 0.5, baselineY, { align: 'right' });
  }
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

function safeLineFit(doc: JsPDFInstance, text: string, maxWidth: number): string {
  if (!text) return '';
  if (doc.getTextWidth(text) <= maxWidth) return text;
  let clipped = text;
  while (clipped.length > 1 && doc.getTextWidth(`${clipped}...`) > maxWidth) {
    clipped = clipped.slice(0, -1);
  }
  return `${clipped}...`;
}

function drawPageHeader(
  doc: JsPDFInstance,
  bill: BillDetail,
  shop: ShopProfile | null | undefined,
  isContinuation: boolean
): number {
  const shopName = (shop?.name || '').trim() || 'Pharmacy Bill';
  const addressParts = [shop?.address?.trim(), shop?.jurisdiction?.trim()].filter(Boolean);
  const addressLine = addressParts.join(' · ');

  const contactBits: string[] = [];
  if (shop?.phone?.trim()) contactBits.push(`Ph: ${shop.phone.trim()}`);
  if (shop?.gstin?.trim()) contactBits.push(`GSTIN: ${shop.gstin.trim()}`);
  if (shop?.licence?.trim()) contactBits.push(`DL No: ${shop.licence.trim()}`);

  const docTitle =
    String(bill.sale_type || '').toLowerCase() === 'credit'
      ? 'CREDIT MEMO'
      : 'CASH MEMO';

  // Compute header band height dynamically so wrapped names/DL numbers never clip
  doc.setFont('helvetica', 'bold');
  doc.setFontSize(isContinuation ? 9.8 : 11.2);
  const nameLines: string[] = doc.splitTextToSize(shopName, CONTENT_W - 39).slice(0, 2);

  let addrLines: string[] = [];
  let contactLines: string[] = [];
  if (!isContinuation) {
    doc.setFont('helvetica', 'normal');
    doc.setFontSize(7.4);
    if (addressLine) {
      addrLines = doc.splitTextToSize(addressLine, CONTENT_W - 8).slice(0, 2);
    }
    if (contactBits.length > 0) {
      doc.setFontSize(6.8);
      contactLines = doc.splitTextToSize(contactBits.join('  |  '), CONTENT_W - 8).slice(0, 2);
    }
  }

  const bandPadTop = isContinuation ? 3.2 : 3.8;
  const nameLineH = isContinuation ? 4.1 : 4.8;
  const addrLineH = 3.1;
  const contactLineH = 2.9;
  const bandPadBottom = isContinuation ? 2.6 : 3.2;

  const bandH =
    bandPadTop +
    nameLines.length * nameLineH +
    addrLines.length * addrLineH +
    contactLines.length * contactLineH +
    (addrLines.length || contactLines.length ? 1.2 : 0) +
    bandPadBottom;

  // Deep teal header band (solid flat fill, no gradient)
  doc.setFillColor(TEAL_DARK[0], TEAL_DARK[1], TEAL_DARK[2]);
  doc.rect(MARGIN_L, MARGIN_TOP, CONTENT_W, bandH, 'F');

  // Shop name (white bold)
  let curY = MARGIN_TOP + bandPadTop + (isContinuation ? 2.6 : 3.2);
  doc.setTextColor(WHITE[0], WHITE[1], WHITE[2]);
  doc.setFont('helvetica', 'bold');
  doc.setFontSize(isContinuation ? 9.8 : 11.2);
  for (const line of nameLines) {
    doc.text(line, MARGIN_L + 3.5, curY);
    curY += nameLineH;
  }

  // Right-side document badge inside header band
  doc.setFillColor(WHITE[0], WHITE[1], WHITE[2]);
  doc.rect(MARGIN_L + CONTENT_W - 31.5, MARGIN_TOP + 3.2, 28, 5.4, 'F');
  doc.setTextColor(TEAL_DARK[0], TEAL_DARK[1], TEAL_DARK[2]);
  doc.setFont('helvetica', 'bold');
  doc.setFontSize(7.0);
  doc.text(docTitle, MARGIN_L + CONTENT_W - 17.5, MARGIN_TOP + 6.9, { align: 'center' });

  if (!isContinuation) {
    curY -= 0.7;
    if (addrLines.length > 0) {
      doc.setFont('helvetica', 'normal');
      doc.setFontSize(7.4);
      doc.setTextColor(TEAL_SUB[0], TEAL_SUB[1], TEAL_SUB[2]);
      for (const line of addrLines) {
        doc.text(line, MARGIN_L + 3.5, curY);
        curY += addrLineH;
      }
    }
    if (contactLines.length > 0) {
      doc.setFont('helvetica', 'normal');
      doc.setFontSize(6.8);
      doc.setTextColor(WHITE[0], WHITE[1], WHITE[2]);
      curY += 0.4;
      for (const line of contactLines) {
        doc.text(line, MARGIN_L + 3.5, curY);
        curY += contactLineH;
      }
    }
  }

  let y = MARGIN_TOP + bandH;

  // Bill Metadata Box
  if (isContinuation) {
    const metaH = 7.2;
    doc.setFillColor(TEAL_SOFT[0], TEAL_SOFT[1], TEAL_SOFT[2]);
    doc.rect(MARGIN_L, y, CONTENT_W, metaH, 'F');
    doc.setDrawColor(BORDER[0], BORDER[1], BORDER[2]);
    doc.setLineWidth(0.25);
    doc.rect(MARGIN_L, y, CONTENT_W, metaH, 'S');
    doc.setFont('helvetica', 'bold');
    doc.setFontSize(7.5);
    doc.setTextColor(TEAL_INK[0], TEAL_INK[1], TEAL_INK[2]);
    doc.text(`Bill No: ${bill.bill_no} (Continued)`, MARGIN_L + 3, y + 4.8);
    if (bill.sale_date) {
      doc.setFont('helvetica', 'normal');
      doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
      doc.text(`Date: ${bill.sale_date}`, MARGIN_L + CONTENT_W - 3, y + 4.8, { align: 'right' });
    }
    return y + metaH + 2.6;
  }

  const partyName = (bill.patient_name || bill.customer_name || 'Walk-in Customer').trim();
  const leftPairs: Array<[string, string]> = [['Patient/Customer', partyName]];
  if (bill.customer_phone?.trim()) leftPairs.push(['Mobile', bill.customer_phone.trim()]);
  if (bill.doctor_name?.trim()) leftPairs.push(['Doctor', bill.doctor_name.trim()]);

  const dateStr = [bill.sale_date, bill.sale_time].filter(Boolean).join('  ');
  const rightPairs: Array<[string, string]> = [['Bill No', bill.bill_no || '-']];
  if (dateStr) rightPairs.push(['Date', dateStr]);
  if (bill.sale_type) rightPairs.push(['Payment', bill.sale_type]);

  const metaLineH = 3.9;
  const rows = Math.max(leftPairs.length, rightPairs.length);
  const metaH = rows * metaLineH + 4.2;

  doc.setFillColor(WHITE[0], WHITE[1], WHITE[2]);
  doc.rect(MARGIN_L, y, CONTENT_W, metaH, 'F');
  doc.setDrawColor(BORDER[0], BORDER[1], BORDER[2]);
  doc.setLineWidth(0.25);
  doc.rect(MARGIN_L, y, CONTENT_W, metaH, 'S');
  // Subtle vertical divider between left and right columns
  doc.line(MARGIN_L + 72, y, MARGIN_L + 72, y + metaH);

  leftPairs.forEach(([label, val], idx) => {
    const ry = y + 4.4 + idx * metaLineH;
    doc.setFont('helvetica', 'bold');
    doc.setFontSize(7.3);
    doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
    doc.text(`${label}:`, MARGIN_L + 3, ry);
    const labelW = doc.getTextWidth(`${label}: `);
    doc.setFont('helvetica', idx === 0 ? 'bold' : 'normal');
    doc.setTextColor(INK[0], INK[1], INK[2]);
    doc.text(safeLineFit(doc, val, 66 - labelW), MARGIN_L + 3 + labelW, ry);
  });

  rightPairs.forEach(([label, val], idx) => {
    const ry = y + 4.4 + idx * metaLineH;
    doc.setFont('helvetica', 'bold');
    doc.setFontSize(7.3);
    doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
    doc.text(`${label}:`, MARGIN_L + 75, ry);
    const isMode = label === 'Payment';
    doc.setFont('helvetica', idx === 0 || isMode ? 'bold' : 'normal');
    doc.setTextColor(isMode ? TEAL_DARK[0] : INK[0], isMode ? TEAL_DARK[1] : INK[1], isMode ? TEAL_DARK[2] : INK[2]);
    doc.text(safeLineFit(doc, val, 39), MARGIN_L + CONTENT_W - 3, ry, { align: 'right' });
  });

  return y + metaH + 3.0;
}

function drawTableHeader(doc: JsPDFInstance, y: number, columns: ColSpec[]): number {
  const h = 6.2;
  doc.setFillColor(TEAL_SOFT[0], TEAL_SOFT[1], TEAL_SOFT[2]);
  doc.rect(MARGIN_L, y, CONTENT_W, h, 'F');
  doc.setDrawColor(TEAL_DARK[0], TEAL_DARK[1], TEAL_DARK[2]);
  doc.setLineWidth(0.32);
  doc.line(MARGIN_L, y, MARGIN_L + CONTENT_W, y);
  doc.line(MARGIN_L, y + h, MARGIN_L + CONTENT_W, y + h);

  doc.setFont('helvetica', 'bold');
  doc.setFontSize(6.9);
  doc.setTextColor(TEAL_INK[0], TEAL_INK[1], TEAL_INK[2]);

  let x = MARGIN_L;
  for (const col of columns) {
    const tx =
      col.align === 'right'
        ? x + col.width - 1.5
        : col.align === 'center'
          ? x + col.width / 2
          : x + 1.5;
    doc.text(col.label, tx, y + 4.15, { align: col.align });
    x += col.width;
  }
  return y + h;
}

function measureTotalsBlockHeight(
  doc: JsPDFInstance,
  bill: BillDetail,
  gstRows: GstSlabBreakup[]
): number {
  let rightRows = 1; // Sub Total
  if (typeof bill.discount === 'number' && Math.abs(bill.discount) > 0.005) rightRows += 1;
  if (typeof bill.round_off === 'number' && Math.abs(bill.round_off) > 0.005) rightRows += 1;
  const paidRow = typeof bill.paid_amount === 'number' ? 1 : 0;
  const rightH = rightRows * 4.2 + 8.6 + paidRow * 4.2 + 3.0;

  let leftH = 0;
  if (gstRows.length > 0) {
    leftH += 5.2 + gstRows.length * 3.8 + 2.5;
  }
  const grandTotal = bill.net_amount ?? bill.total_amount ?? 0;
  doc.setFont('helvetica', 'normal');
  doc.setFontSize(6.9);
  const wordsLines: string[] = doc.splitTextToSize(amountToIndianWords(grandTotal), 60);
  leftH += 4.2 + wordsLines.length * 3.2 + 2;
  if (bill.remarks?.trim()) {
    const rLines: string[] = doc.splitTextToSize(`Remarks: ${bill.remarks.trim()}`, 60);
    leftH += rLines.length * 3.0 + 1.5;
  }
  return Math.max(rightH, leftH) + 3.0;
}

function drawTotalsSection(
  doc: JsPDFInstance,
  y: number,
  bill: BillDetail,
  gstRows: GstSlabBreakup[]
): number {
  const leftW = 62;
  const rightX = MARGIN_L + 66;
  const rightW = CONTENT_W - 66; // 64 mm

  // Subtle top separator
  doc.setDrawColor(TEAL_DARK[0], TEAL_DARK[1], TEAL_DARK[2]);
  doc.setLineWidth(0.35);
  doc.line(MARGIN_L, y, MARGIN_L + CONTENT_W, y);
  const startY = y + 2.4;

  // Left column: GST breakup (only when provided) + Amount in words + remarks
  let ly = startY;
  if (gstRows.length > 0) {
    doc.setFillColor(TEAL_SOFT[0], TEAL_SOFT[1], TEAL_SOFT[2]);
    doc.rect(MARGIN_L, ly, leftW, 4.4, 'F');
    doc.setDrawColor(BORDER[0], BORDER[1], BORDER[2]);
    doc.setLineWidth(0.2);
    doc.rect(MARGIN_L, ly, leftW, 4.4 + gstRows.length * 3.8, 'S');
    doc.setFont('helvetica', 'bold');
    doc.setFontSize(6.1);
    doc.setTextColor(TEAL_INK[0], TEAL_INK[1], TEAL_INK[2]);
    doc.text('GST%', MARGIN_L + 1.5, ly + 3.0);
    doc.text('Taxable', MARGIN_L + 26, ly + 3.0, { align: 'right' });
    doc.text('CGST', MARGIN_L + 44, ly + 3.0, { align: 'right' });
    doc.text('SGST', MARGIN_L + leftW - 1.5, ly + 3.0, { align: 'right' });
    ly += 4.4;

    doc.setFont('helvetica', 'normal');
    doc.setFontSize(6.1);
    doc.setTextColor(INK[0], INK[1], INK[2]);
    for (const slab of gstRows) {
      const lbl = slab.label || (typeof slab.gst_rate === 'number' ? `${slab.gst_rate}%` : 'GST');
      doc.text(lbl, MARGIN_L + 1.5, ly + 2.7);
      doc.text(formatAmountIN2(slab.taxable_amount), MARGIN_L + 26, ly + 2.7, { align: 'right' });
      doc.text(formatAmountIN2(slab.cgst_amount), MARGIN_L + 44, ly + 2.7, { align: 'right' });
      doc.text(formatAmountIN2(slab.sgst_amount), MARGIN_L + leftW - 1.5, ly + 2.7, { align: 'right' });
      ly += 3.8;
    }
    ly += 2.6;
  }

  const grandTotal = bill.net_amount ?? bill.total_amount ?? 0;
  doc.setFont('helvetica', 'bold');
  doc.setFontSize(6.4);
  doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
  doc.text('Amount in Words:', MARGIN_L, ly + 2.4);
  ly += 3.4;
  doc.setFont('helvetica', 'normal');
  doc.setFontSize(6.9);
  doc.setTextColor(INK[0], INK[1], INK[2]);
  const wordsLines: string[] = doc.splitTextToSize(amountToIndianWords(grandTotal), leftW - 1);
  for (const wl of wordsLines) {
    doc.text(wl, MARGIN_L, ly + 2.2);
    ly += 3.2;
  }

  if (bill.remarks?.trim()) {
    ly += 1.0;
    doc.setFont('helvetica', 'normal');
    doc.setFontSize(6.5);
    doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
    const rLines: string[] = doc.splitTextToSize(`Remarks: ${bill.remarks.trim()}`, leftW - 1);
    for (const rl of rLines) {
      doc.text(rl, MARGIN_L, ly + 2.2);
      ly += 3.0;
    }
  }

  // Right column: Subtotal, Discount, Round Off, Grand Total box, Paid
  let ry = startY + 2.5;
  const labelX = rightX + 2;
  const valRightX = rightX + rightW - 2;

  const drawKv = (label: string, val: number, showSign = false) => {
    doc.setFont('helvetica', 'normal');
    doc.setFontSize(7.6);
    doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
    doc.text(label, labelX, ry);
    drawRightCurrency(doc, val, valRightX, ry, 7.6, INK, { showSign });
    ry += 4.2;
  };

  drawKv('Sub Total', Number(bill.total_amount ?? grandTotal));
  if (typeof bill.discount === 'number' && Math.abs(bill.discount) > 0.005) {
    drawKv('Discount', -Math.abs(bill.discount));
  }
  if (typeof bill.round_off === 'number' && Math.abs(bill.round_off) > 0.005) {
    drawKv('Round Off', bill.round_off, true);
  }

  // Grand Total box
  const gtTop = ry - 1.2;
  const gtH = 7.8;
  doc.setFillColor(TEAL_SOFT[0], TEAL_SOFT[1], TEAL_SOFT[2]);
  doc.rect(rightX, gtTop, rightW, gtH, 'F');
  doc.setDrawColor(TEAL_DARK[0], TEAL_DARK[1], TEAL_DARK[2]);
  doc.setLineWidth(0.4);
  doc.rect(rightX, gtTop, rightW, gtH, 'S');

  doc.setFont('helvetica', 'bold');
  doc.setFontSize(8.2);
  doc.setTextColor(TEAL_INK[0], TEAL_INK[1], TEAL_INK[2]);
  doc.text('Grand Total', labelX, gtTop + 5.1);
  drawRightCurrency(doc, grandTotal, valRightX, gtTop + 5.15, 9.6, TEAL_DARK, { bold: true });
  ry = gtTop + gtH + 3.6;

  if (typeof bill.paid_amount === 'number') {
    drawKv('Paid Amount', bill.paid_amount);
  }

  return Math.max(ly, ry) + 1.5;
}

function drawFooter(
  doc: JsPDFInstance,
  shop: ShopProfile | null | undefined,
  pageNum: number,
  totalPages: number,
  isLastPage: boolean
): void {
  const shopName = (shop?.name || 'Pharmacy').trim();
  const footTop = PAGE_H - MARGIN_BOTTOM - (isLastPage ? 15.5 : 6.0);

  doc.setDrawColor(BORDER[0], BORDER[1], BORDER[2]);
  doc.setLineWidth(0.25);
  doc.line(MARGIN_L, footTop, MARGIN_L + CONTENT_W, footTop);

  if (isLastPage) {
    const errorsText = shop?.jurisdiction?.trim()
      ? `E & O E. Subject to ${shop.jurisdiction.trim()} Jurisdiction`
      : 'E & O E.';

    doc.setFont('helvetica', 'normal');
    doc.setFontSize(6.5);
    doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
    doc.text(errorsText, MARGIN_L, footTop + 3.7);

    doc.setFont('helvetica', 'bold');
    doc.setFontSize(6.6);
    doc.setTextColor(TEAL_INK[0], TEAL_INK[1], TEAL_INK[2]);
    doc.text(`Thank you! ${safeLineFit(doc, shopName, 60)}`, MARGIN_L, footTop + 7.8);

    doc.setFont('helvetica', 'bold');
    doc.setFontSize(6.2);
    doc.setTextColor(INK[0], INK[1], INK[2]);
    doc.text(safeLineFit(doc, `For ${shopName}`, 64), MARGIN_L + CONTENT_W, footTop + 3.7, {
      align: 'right',
    });
    doc.setFont('helvetica', 'normal');
    doc.setFontSize(6.3);
    doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
    doc.text('Pharmacist / Sign', MARGIN_L + CONTENT_W, footTop + 10.6, { align: 'right' });

    doc.setFontSize(6.2);
    doc.text(`Page ${pageNum} of ${totalPages}`, MARGIN_L, footTop + 13.4);
  } else {
    doc.setFont('helvetica', 'normal');
    doc.setFontSize(6.3);
    doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
    doc.text(`Continued on next page...`, MARGIN_L, footTop + 4.0);
    doc.text(`Page ${pageNum} of ${totalPages}`, MARGIN_L + CONTENT_W, footTop + 4.0, {
      align: 'right',
    });
  }
}

export async function generateBillPdf(
  bill: BillDetail,
  shop?: ShopProfile | null
): Promise<GeneratedBillPdf> {
  const { jsPDF } = await import('jspdf');
  const doc = new jsPDF({
    orientation: 'portrait',
    unit: 'mm',
    format: 'a5',
    compress: true,
  });

  const items: BillLineItem[] = Array.isArray(bill.items) ? bill.items : [];
  const hasRateColumn = items.some((it) => typeof it.rate === 'number' && Number.isFinite(it.rate));
  const gstRows: GstSlabBreakup[] = Array.isArray(bill.gst_breakup)
    ? bill.gst_breakup.filter(
        (g) => g && (g.taxable_amount || g.cgst_amount || g.sgst_amount)
      )
    : [];
  const columns = getColumns(hasRateColumn);

  const nonLastBottomY = PAGE_H - MARGIN_BOTTOM - 8.0;
  const lastPageFooterReserve = 17.5;
  const lastPageBottomY = PAGE_H - MARGIN_BOTTOM - lastPageFooterReserve;

  const itemPlacements: GeneratedBillPdf['itemPlacements'] = [];
  let pageNum = 1;
  let y = drawPageHeader(doc, bill, shop, false);
  y = drawTableHeader(doc, y, columns);

  const startNewPage = () => {
    doc.addPage('a5', 'portrait');
    pageNum += 1;
    y = drawPageHeader(doc, bill, shop, true);
    y = drawTableHeader(doc, y, columns);
  };

  if (items.length === 0) {
    doc.setFont('helvetica', 'italic');
    doc.setFontSize(7.5);
    doc.setTextColor(MUTED[0], MUTED[1], MUTED[2]);
    doc.text('No line items recorded on this bill.', MARGIN_L + CONTENT_W / 2, y + 6, {
      align: 'center',
    });
    y += 10;
  } else {
    items.forEach((item, idx) => {
      doc.setFont('helvetica', 'normal');
      doc.setFontSize(6.9);
      const itemCol = columns.find((c) => c.key === 'item')!;
      const nameLines: string[] = doc.splitTextToSize(
        String(item.item_name || ''),
        itemCol.width - 3
      );
      const lineCount = Math.max(1, nameLines.length);
      const lineH = 3.05;
      const rowH = Math.max(5.2, lineCount * lineH + 2.0);

      if (y + rowH > nonLastBottomY) {
        startNewPage();
      }

      const rowTop = y;
      if (idx % 2 === 1) {
        doc.setFillColor(ROW_ALT[0], ROW_ALT[1], ROW_ALT[2]);
        doc.rect(MARGIN_L, rowTop, CONTENT_W, rowH, 'F');
      }
      doc.setDrawColor(BORDER[0], BORDER[1], BORDER[2]);
      doc.setLineWidth(0.14);
      doc.line(MARGIN_L, rowTop + rowH, MARGIN_L + CONTENT_W, rowTop + rowH);

      let x = MARGIN_L;
      const firstLineY = rowTop + 3.45;
      for (const col of columns) {
        doc.setFont('helvetica', col.key === 'amount' ? 'bold' : 'normal');
        doc.setFontSize(6.85);
        doc.setTextColor(INK[0], INK[1], INK[2]);

        if (col.key === 'idx') {
          doc.text(String(idx + 1), x + col.width / 2, firstLineY, { align: 'center' });
        } else if (col.key === 'item') {
          nameLines.forEach((nl, lIdx) => {
            doc.text(nl, x + 1.5, firstLineY + lIdx * lineH);
          });
        } else if (col.key === 'batch') {
          doc.text(safeLineFit(doc, item.batch_no || '-', col.width - 2.4), x + 1.2, firstLineY);
        } else if (col.key === 'exp') {
          doc.text(
            safeLineFit(doc, formatBillExpiry(item.expiry) || '-', col.width - 2.0),
            x + 1.0,
            firstLineY
          );
        } else if (col.key === 'qty') {
          doc.text(qtyFormatter.format(Number(item.qty ?? 0)), x + col.width - 1.5, firstLineY, {
            align: 'right',
          });
        } else if (col.key === 'mrp') {
          const text =
            typeof item.mrp === 'number' && Number.isFinite(item.mrp)
              ? formatAmountIN2(item.mrp)
              : '-';
          doc.text(text, x + col.width - 1.5, firstLineY, { align: 'right' });
        } else if (col.key === 'rate') {
          const text =
            typeof item.rate === 'number' && Number.isFinite(item.rate)
              ? formatAmountIN2(item.rate)
              : '-';
          doc.text(text, x + col.width - 1.5, firstLineY, { align: 'right' });
        } else if (col.key === 'amount') {
          drawRightCurrency(doc, Number(item.amount ?? 0), x + col.width - 1.5, firstLineY, 6.75, INK, {
            bold: true,
            withRupee: false,
          });
        }
        x += col.width;
      }

      itemPlacements.push({
        page: pageNum,
        topMm: rowTop,
        bottomMm: rowTop + rowH,
        itemName: String(item.item_name || ''),
      });
      y += rowH;
    });
  }

  // Ensure Totals + Footer fit cleanly on the LAST page only (no overlap!)
  const totalsH = measureTotalsBlockHeight(doc, bill, gstRows);
  if (y + 2.5 + totalsH > lastPageBottomY) {
    doc.addPage('a5', 'portrait');
    pageNum += 1;
    y = drawPageHeader(doc, bill, shop, true);
  }
  const totalsPage = pageNum;
  drawTotalsSection(doc, y + 2.0, bill, gstRows);

  // Stamp footers on every page with accurate Page X of Y
  const totalPages = doc.getNumberOfPages();
  for (let p = 1; p <= totalPages; p += 1) {
    doc.setPage(p);
    drawFooter(doc, shop, p, totalPages, p === totalPages);
  }

  // Sanity overlap verification for tests & reliability
  let hasOverlap = false;
  for (let i = 1; i < itemPlacements.length; i += 1) {
    const prev = itemPlacements[i - 1];
    const curr = itemPlacements[i];
    if (prev.page === curr.page && curr.topMm < prev.bottomMm - 0.01) {
      hasOverlap = true;
      break;
    }
  }

  const arrayBuffer = doc.output('arraybuffer');
  const bytes = new Uint8Array(arrayBuffer);
  return {
    fileName: sanitizeBillFileName(bill.bill_no),
    bytes,
    base64: uint8ToBase64(bytes),
    pageCount: totalPages,
    hasRateColumn,
    hasGstBreakup: gstRows.length > 0,
    hasOverlap,
    totalsPage,
    itemPlacements,
  };
}
