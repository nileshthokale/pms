import type { AlertsPayload, BillDetail, Lang, ShopProfile } from '../types';
import { formatINR, formatNumberIN } from './format';

const plainAmountFormatter = new Intl.NumberFormat('en-IN', {
  maximumFractionDigits: 0,
});

const plainAmount2Formatter = new Intl.NumberFormat('en-IN', {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

function formatPlainAmountIN(value: number): string {
  const abs = Math.abs(Number(value) || 0);
  if (Math.abs(abs - Math.round(abs)) >= 0.005) {
    return plainAmount2Formatter.format(abs);
  }
  return plainAmountFormatter.format(Math.round(abs));
}

export function normalizeWhatsAppPhone(phone: string | null | undefined): string | null {
  if (!phone) return null;
  const digits = String(phone).replace(/\D/g, '');
  if (!digits) return null;
  if (/^0+$/.test(digits)) return null;
  if (digits.length === 10) {
    return `91${digits}`;
  }
  if (digits.length >= 11 && digits.length <= 15) {
    return digits;
  }
  return null;
}

export function buildUdhariReminderText(params: {
  customerName: string;
  shopName?: string | null;
  amount: number;
  lang: Lang;
}): string {
  const name = String(params.customerName || '').trim() || 'Customer';
  const shop = String(params.shopName || '').trim();
  const amountText = formatPlainAmountIN(params.amount);

  if (params.lang !== 'en') {
    const shopPart = shop ? `${shop} se` : 'hamari dukan se';
    return `Namaste ${name} ji, ${shopPart}. Aapka udhari balance Rs ${amountText} hai. Kripya jald bhugtan karein. Dhanyavaad.`;
  }

  const shopPart = shop ? `from ${shop}` : 'from our pharmacy';
  return `Hello ${name}, this is ${shopPart}. Your pending credit balance is Rs ${amountText}. Kindly arrange payment soon. Thank you.`;
}

export function buildUdhariWhatsAppUrl(params: {
  phone: string | null | undefined;
  customerName: string;
  shopName?: string | null;
  amount: number;
  lang: Lang;
}): string | null {
  const normalized = normalizeWhatsAppPhone(params.phone);
  if (!normalized) return null;
  const text = buildUdhariReminderText(params);
  return `https://wa.me/${normalized}?text=${encodeURIComponent(text)}`;
}

export function buildExpiryShareText(
  alerts: AlertsPayload,
  shopName: string | null | undefined,
  lang: Lang
): string {
  const shop = String(shopName || '').trim();
  const lines: string[] = [];

  if (shop) {
    lines.push(`*${shop}*`);
  }
  lines.push(
    lang === 'mr' ? '*मुदत संपलेली / लवकरच संपणारी औषधे यादी*' : '*Expired & Expiring Soon Stock List*'
  );

  const expired = Array.isArray(alerts.expired) ? alerts.expired : [];
  const exp30 = Array.isArray(alerts.expiring_30) ? alerts.expiring_30 : [];

  const MAX_SHARE_ROWS = 30;

  lines.push('');
  lines.push(
    lang === 'mr'
      ? `*मुदत संपलेली (${expired.length}):*`
      : `*Expired (${expired.length}):*`
  );
  if (expired.length === 0) {
    lines.push(lang === 'mr' ? 'कोणतीही बॅच नाही' : 'None');
  } else {
    expired.slice(0, MAX_SHARE_ROWS).forEach((b, idx) => {
      const batch = b.batch_no ? ` [B:${b.batch_no}]` : '';
      const exp = b.expiry ? ` Exp:${b.expiry}` : '';
      const qty = formatNumberIN(b.qty, true);
      const val =
        typeof b.mrp_value === 'number' && Number.isFinite(b.mrp_value)
          ? ` | MRP Val: ${formatINR(b.mrp_value, { synced: true })}`
          : '';
      lines.push(`${idx + 1}. ${b.item_name}${batch}${exp} | Qty: ${qty}${val}`);
    });
    if (expired.length > MAX_SHARE_ROWS) {
      const more = expired.length - MAX_SHARE_ROWS;
      lines.push(
        lang === 'mr'
          ? `...आणि आणखी ${more} बॅचेस (एकूण ${expired.length})`
          : `...and ${more} more batches (${expired.length} total)`
      );
    }
  }

  lines.push('');
  lines.push(
    lang === 'mr'
      ? `*३० दिवसांत मुदत संपणारी (${exp30.length}):*`
      : `*Expiring in 30 days (${exp30.length}):*`
  );
  if (exp30.length === 0) {
    lines.push(lang === 'mr' ? 'कोणतीही बॅच नाही' : 'None');
  } else {
    exp30.slice(0, MAX_SHARE_ROWS).forEach((b, idx) => {
      const batch = b.batch_no ? ` [B:${b.batch_no}]` : '';
      const exp = b.expiry ? ` Exp:${b.expiry}` : '';
      const days =
        typeof b.days_to_expiry === 'number' && Number.isFinite(b.days_to_expiry)
          ? ` (${b.days_to_expiry}d)`
          : '';
      const qty = formatNumberIN(b.qty, true);
      const val =
        typeof b.mrp_value === 'number' && Number.isFinite(b.mrp_value)
          ? ` | MRP Val: ${formatINR(b.mrp_value, { synced: true })}`
          : '';
      lines.push(`${idx + 1}. ${b.item_name}${batch}${exp}${days} | Qty: ${qty}${val}`);
    });
    if (exp30.length > MAX_SHARE_ROWS) {
      const more = exp30.length - MAX_SHARE_ROWS;
      lines.push(
        lang === 'mr'
          ? `...आणि आणखी ${more} बॅचेस (एकूण ${exp30.length})`
          : `...and ${more} more batches (${exp30.length} total)`
      );
    }
  }

  const totalExpiredMrp = Number(alerts.values?.expired_mrp || 0);
  const total30Mrp = Number(alerts.values?.expiring_30_mrp || 0);
  lines.push('');
  lines.push(
    lang === 'mr'
      ? `एकूण MRP मूल्य (संपलेली): ${formatINR(totalExpiredMrp, { synced: true })}`
      : `Total MRP Value (Expired): ${formatINR(totalExpiredMrp, { synced: true })}`
  );
  lines.push(
    lang === 'mr'
      ? `एकूण MRP मूल्य (३० दिवस): ${formatINR(total30Mrp, { synced: true })}`
      : `Total MRP Value (30d): ${formatINR(total30Mrp, { synced: true })}`
  );
  lines.push('');
  lines.push(
    lang === 'mr'
      ? 'कृपया परतफेड / बदलण्याबाबत कळवा. धन्यवाद!'
      : 'Please advise on return / replacement. Thank you!'
  );

  return lines.join('\n');
}

export function buildBillWhatsAppText(
  bill: BillDetail,
  shop?: ShopProfile | null
): string {
  const shopName = (shop?.name || '').trim();
  const lines: string[] = shopName ? [`*${shopName}*`] : [];

  if (shop?.address) {
    lines.push(shop.address.trim());
  }
  if (shop?.phone) {
    lines.push(`Ph: ${shop.phone.trim()}`);
  }

  if (lines.length > 0) {
    lines.push('------------------------');
  }
  const datePart = [bill.sale_date, bill.sale_time].filter(Boolean).join(' ');
  lines.push(`Bill No: *${bill.bill_no}*`);
  if (datePart) {
    lines.push(`Date: ${datePart}`);
  }

  const partyName = bill.patient_name || bill.customer_name;
  if (partyName) {
    lines.push(`Patient/Customer: ${partyName}`);
  }
  if (bill.doctor_name) {
    lines.push(`Doctor: ${bill.doctor_name}`);
  }
  if (bill.sale_type) {
    lines.push(`Mode: ${bill.sale_type}`);
  }

  lines.push('------------------------');
  lines.push('*Items:*');

  const items = Array.isArray(bill.items) ? bill.items : [];
  if (items.length === 0) {
    lines.push('(No line items)');
  } else {
    items.forEach((item, idx) => {
      const batchPart = item.batch_no ? ` [B:${item.batch_no}]` : '';
      const amountText = formatINR(item.amount ?? null, { synced: true });
      lines.push(
        `${idx + 1}. ${item.item_name}${batchPart} x ${item.qty} = ${amountText}`
      );
    });
  }

  lines.push('------------------------');
  if (typeof bill.total_amount === 'number' && Math.abs(bill.discount ?? 0) > 0.005) {
    lines.push(`Sub Total: ${formatINR(bill.total_amount, { synced: true })}`);
  }
  if (typeof bill.discount === 'number' && Math.abs(bill.discount) > 0.005) {
    lines.push(`Discount: -${formatINR(Math.abs(bill.discount), { synced: true })}`);
  }
  if (typeof bill.round_off === 'number' && Math.abs(bill.round_off) > 0.005) {
    lines.push(
      `Round Off: ${formatINR(bill.round_off, { synced: true, showSign: true })}`
    );
  }
  lines.push(`*Net Amount: ${formatINR(bill.net_amount ?? bill.total_amount, { synced: true })}*`);

  if (typeof bill.paid_amount === 'number' && bill.paid_amount > 0) {
    lines.push(`Paid: ${formatINR(bill.paid_amount, { synced: true })}`);
  }

  lines.push('');
  lines.push('Thank you! Get well soon.');

  return lines.join('\n');
}

export function buildWhatsAppShareUrl(text: string): string {
  return `https://wa.me/?text=${encodeURIComponent(text)}`;
}
