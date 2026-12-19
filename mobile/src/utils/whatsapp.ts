import type { BillDetail, ShopProfile } from '../types';
import { formatINR } from './format';

export function buildBillWhatsAppText(
  bill: BillDetail,
  shop?: ShopProfile | null
): string {
  const shopName = (shop?.name || 'Pharmacy').trim();
  const lines: string[] = [`*${shopName}*`];

  if (shop?.address) {
    lines.push(shop.address.trim());
  }
  if (shop?.phone) {
    lines.push(`Ph: ${shop.phone.trim()}`);
  }

  lines.push('------------------------');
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
