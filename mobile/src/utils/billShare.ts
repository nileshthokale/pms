import { Capacitor } from '@capacitor/core';
import { Directory, Filesystem } from '@capacitor/filesystem';
import { Share } from '@capacitor/share';
import type { BillDetail, ShopProfile } from '../types';
import type { GeneratedBillPdf } from './billPdf';
import { formatINR } from './format';

export type PdfActionKind =
  | 'shared_native'
  | 'shared_web'
  | 'downloaded'
  | 'downloaded_fallback'
  | 'saved_native'
  | 'cancelled';

export interface PdfActionResult {
  kind: PdfActionKind;
  detail?: string;
}

export interface ShareablePdf {
  fileName: string;
  bytes: Uint8Array;
  base64: string;
}

function triggerBrowserDownload(pdf: ShareablePdf): void {
  const safeBytes = new Uint8Array(pdf.bytes.length);
  safeBytes.set(pdf.bytes);
  const blob = new Blob([safeBytes.buffer], { type: 'application/pdf' });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement('a');
  anchor.href = url;
  anchor.download = pdf.fileName;
  anchor.rel = 'noopener';
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  window.setTimeout(() => URL.revokeObjectURL(url), 1500);
}

function buildShareCaption(bill: BillDetail, shop?: ShopProfile | null): string {
  const shopName = (shop?.name || 'Pharmacy').trim();
  const net = formatINR(bill.net_amount ?? bill.total_amount, { synced: true });
  return `${shopName} — Bill #${bill.bill_no} (${net})`;
}

function isAbortOrCancel(err: unknown): boolean {
  if (!err || typeof err !== 'object') return false;
  const name = String((err as { name?: string }).name || '');
  const message = String((err as { message?: string }).message || '').toLowerCase();
  return name === 'AbortError' || message.includes('cancel');
}

export async function sharePdfDocument(
  pdf: ShareablePdf,
  caption: string,
  dialogTitle = 'Share PDF'
): Promise<PdfActionResult> {
  if (Capacitor.isNativePlatform()) {
    try {
      const written = await Filesystem.writeFile({
        path: pdf.fileName,
        data: pdf.base64,
        directory: Directory.Cache,
        recursive: true,
      });
      await Share.share({
        title: pdf.fileName,
        text: caption,
        files: [written.uri],
        dialogTitle,
      });
      return { kind: 'shared_native', detail: pdf.fileName };
    } catch (err) {
      if (isAbortOrCancel(err)) {
        return { kind: 'cancelled' };
      }
      throw err;
    }
  }

  if (typeof navigator !== 'undefined' && typeof navigator.share === 'function') {
    const safeBytes = new Uint8Array(pdf.bytes.length);
    safeBytes.set(pdf.bytes);
    const file = new File([safeBytes.buffer], pdf.fileName, { type: 'application/pdf' });
    const canShareFiles =
      typeof navigator.canShare === 'function' && navigator.canShare({ files: [file] });
    if (canShareFiles) {
      try {
        await navigator.share({
          title: pdf.fileName,
          text: caption,
          files: [file],
        });
        return { kind: 'shared_web', detail: pdf.fileName };
      } catch (err) {
        if (isAbortOrCancel(err)) {
          return { kind: 'cancelled' };
        }
      }
    }
  }

  triggerBrowserDownload(pdf);
  return { kind: 'downloaded_fallback', detail: pdf.fileName };
}

export async function shareBillPdf(
  pdf: GeneratedBillPdf,
  bill: BillDetail,
  shop?: ShopProfile | null
): Promise<PdfActionResult> {
  return sharePdfDocument(pdf, buildShareCaption(bill, shop), 'Share Bill PDF');
}

export async function downloadBillPdf(pdf: GeneratedBillPdf): Promise<PdfActionResult> {
  if (Capacitor.isNativePlatform()) {
    try {
      await Filesystem.writeFile({
        path: pdf.fileName,
        data: pdf.base64,
        directory: Directory.Documents,
        recursive: true,
      });
      return { kind: 'saved_native', detail: `Documents/${pdf.fileName}` };
    } catch {
      // Scoped storage fallback: cache + share sheet so owner can Save to Files
      const written = await Filesystem.writeFile({
        path: pdf.fileName,
        data: pdf.base64,
        directory: Directory.Cache,
        recursive: true,
      });
      await Share.share({
        title: pdf.fileName,
        files: [written.uri],
        dialogTitle: 'Save Bill PDF',
      });
      return { kind: 'shared_native', detail: pdf.fileName };
    }
  }

  triggerBrowserDownload(pdf);
  return { kind: 'downloaded', detail: pdf.fileName };
}
