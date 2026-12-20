export type Lang = 'en' | 'mr';

export type TabKey = 'home' | 'stock' | 'udhari' | 'bills' | 'more';

export type StockFilter =
  | 'all'
  | 'low_stock'
  | 'expiring_30'
  | 'expiring_60'
  | 'expiring_90'
  | 'expired';

export type MobileStatus = 'pending' | 'approved' | 'revoked';

export type BillShareType = 'pdf_share' | 'pdf_download' | 'whatsapp_text';

export interface DeviceTraits {
  device_name: string;
  device_model: string;
  manufacturer: string;
  platform: string;
  os_version: string;
  app_version: string;
  app_build: string;
  install_id: string;
  language: string;
  timezone: string;
}

export interface ConnectPayload {
  license_key: string;
  device_name: string;
  device_model?: string;
  manufacturer?: string;
  platform?: string;
  os_version?: string;
  app_version?: string;
  app_build?: string;
  install_id?: string;
  language?: string;
  timezone?: string;
  location_sharing?: string;
  lat?: number;
  lng?: number;
  accuracy_m?: number;
}

export interface ConnectResponse {
  device_id: string;
  mobile_token: string;
  status: MobileStatus;
  shop_name?: string;
  mobile_limit?: number;
  connect_count?: number;
  revoked_fingerprint?: boolean;
  message?: string;
}

export interface OwnerStatusResponse {
  device_id: string;
  device_name: string;
  status: MobileStatus;
  license_valid: boolean;
  license_status?: string;
  shop_name?: string;
  last_synced_at?: string | null;
  reason?: string | null;
  location_sharing?: string | null;
  location_at?: string | null;
}

export interface LocationFix {
  lat: number;
  lng: number;
  accuracy_m?: number | null;
}

export interface ShopProfile {
  name?: string;
  address?: string;
  jurisdiction?: string;
  phone?: string;
  gstin?: string;
  licence?: string;
  financial_year?: string;
}

export interface TopSoldItem {
  item_id?: string | number;
  item_name: string;
  qty: number;
  amount: number;
}

export interface OwnerSummaryData {
  today_sales?: number | null;
  today_sales_count?: number | null;
  today_purchase?: number | null;
  today_purchase_count?: number | null;
  cash_balance?: number | null;
  bank_balance?: number | null;
  cash_plus_bank?: number | null;
  customer_outstanding_total?: number | null;
  supplier_outstanding_total?: number | null;
  expired_count?: number | null;
  expiring_30_count?: number | null;
  expiring_60_count?: number | null;
  expiring_90_count?: number | null;
  low_stock_count?: number | null;
  total_stock_items?: number | null;
  total_stock_value_mrp?: number | null;
  top_items?: TopSoldItem[];
}

export interface SummaryResponse {
  has_snapshot: boolean;
  last_synced_at?: string | null;
  business_date?: string | null;
  shop?: ShopProfile | null;
  summary?: OwnerSummaryData | null;
}

export type ExpiryBucket = 'expired' | '30' | '60' | '90' | 'ok' | 'unknown';

export interface StockItem {
  batch_id?: string | number;
  item_id?: string | number;
  item_name: string;
  company_name?: string;
  unit_name?: string;
  pack_size?: string | number;
  batch_no?: string;
  expiry?: string;
  expiry_iso?: string | null;
  days_to_expiry?: number | null;
  expiry_bucket?: ExpiryBucket;
  qty: number;
  reorder_level?: number | null;
  is_low_stock?: boolean;
  mrp?: number | null;
}

export interface StockCounts {
  all: number;
  low_stock: number;
  expiring_30: number;
  expiring_60: number;
  expiring_90: number;
  expired: number;
}

export interface StockResponse {
  has_snapshot: boolean;
  last_synced_at?: string | null;
  total: number;
  counts?: Partial<StockCounts> | null;
  items: StockItem[];
}

export type PartyType = 'customer' | 'supplier';

export interface LedgerEntry {
  date?: string;
  voucher_no?: string;
  voucher_type?: string;
  description?: string;
  debit?: number | null;
  credit?: number | null;
  balance?: number | null;
}

export interface OutstandingParty {
  party_id: string | number;
  party_type: PartyType;
  name: string;
  phone?: string;
  city?: string;
  balance: number;
  balance_type?: 'Dr' | 'Cr' | string;
  ledger_count?: number;
}

export interface OutstandingResponse {
  has_snapshot: boolean;
  last_synced_at?: string | null;
  totals?: {
    customer_receivable?: number | null;
    supplier_payable?: number | null;
  } | null;
  customers: OutstandingParty[];
  suppliers: OutstandingParty[];
}

export interface PartyLedgerResponse {
  has_snapshot: boolean;
  last_synced_at?: string | null;
  party?: OutstandingParty | null;
  ledger: LedgerEntry[];
}

export interface GstSlabBreakup {
  label?: string;
  gst_rate?: number;
  taxable_amount: number;
  cgst_amount: number;
  sgst_amount: number;
}

export interface BillSummary {
  id: string | number;
  bill_no: string;
  sale_date?: string;
  sale_time?: string;
  sale_type?: 'Cash' | 'Credit' | string;
  customer_name?: string;
  customer_phone?: string;
  patient_name?: string;
  doctor_name?: string;
  total_amount?: number | null;
  discount?: number | null;
  round_off?: number | null;
  net_amount?: number | null;
  paid_amount?: number | null;
  items_count?: number | null;
  remarks?: string;
  gst_breakup?: GstSlabBreakup[];
}

export interface BillLineItem {
  item_name: string;
  batch_no?: string;
  expiry?: string;
  qty: number;
  mrp?: number | null;
  rate?: number | null;
  discount?: number | null;
  amount?: number | null;
}

export interface BillDetail extends BillSummary {
  items: BillLineItem[];
}

export interface BillsResponse {
  has_snapshot: boolean;
  last_synced_at?: string | null;
  total: number;
  bills: BillSummary[];
}

export interface BillDetailResponse {
  has_snapshot: boolean;
  last_synced_at?: string | null;
  shop?: ShopProfile | null;
  bill?: BillDetail | null;
}

export interface StoredDeviceMeta {
  device_id: string;
  device_name: string;
  shop_name: string;
  status?: 'pending' | 'approved' | 'revoked';
}

export interface CachedEnvelope<T> {
  cachedAt: string;
  data: T;
}

export type ConnectStep = 'location' | 'traits' | 'request' | 'response';

export interface ConnectAttemptDiagnostics {
  timestamp: string;
  apiBaseHost: string;
  transport: 'native_http' | 'web_fetch';
  stepReached: ConnectStep;
  httpStatus: number | null;
  errorType: string | null;
  errorCode: string | null;
  errorMessage: string | null;
  serverReachable: boolean | null;
  pingStatus: number | null;
  pingError: string | null;
  retried: boolean;
  oemRestrictionHint: boolean;
}

export interface ServerPingResult {
  reachable: boolean;
  status: number;
  host: string;
  transport: 'native_http' | 'web_fetch';
  errorType: string | null;
  errorMessage: string | null;
}
