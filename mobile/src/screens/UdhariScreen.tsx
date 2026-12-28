import { useEffect, useState } from 'react';
import { MapPin, MessageCircle, Phone, Search, X } from 'lucide-react';
import type {
  Lang,
  OutstandingParty,
  OutstandingResponse,
  PartyLedgerResponse,
  PartyType,
} from '../types';
import { t } from '../i18n/translations';
import { getOwnerPartyLedger, logOwnerBillShare } from '../services/api';
import { formatINR } from '../utils/format';
import { buildUdhariWhatsAppUrl } from '../utils/whatsapp';
import { EmptySnapshotCard, SyncStatusBar } from '../components/SyncStatusBar';

interface UdhariScreenProps {
  lang: Lang;
  token: string;
  shopName?: string;
  partyType: PartyType;
  onPartyTypeChange: (type: PartyType) => void;
  search: string;
  onSearchChange: (q: string) => void;
  data: OutstandingResponse | null;
  loading: boolean;
  fromCache: boolean;
  cachedAt: string | null;
  error: string | null;
  nowMs?: number;
  onRefresh: () => void;
  onAuthError: (err: unknown) => void;
}

export function UdhariScreen({
  lang,
  token,
  shopName,
  partyType,
  onPartyTypeChange,
  search,
  onSearchChange,
  data,
  loading,
  fromCache,
  cachedAt,
  error,
  nowMs,
  onRefresh,
  onAuthError,
}: UdhariScreenProps) {
  const strings = t(lang);
  const hasSnapshot = Boolean(data?.has_snapshot);

  const [selectedParty, setSelectedParty] = useState<OutstandingParty | null>(null);
  const [ledgerRes, setLedgerRes] = useState<PartyLedgerResponse | null>(null);
  const [ledgerLoading, setLedgerLoading] = useState(false);
  const [ledgerError, setLedgerError] = useState<string | null>(null);

  useEffect(() => {
    if (!selectedParty) {
      setLedgerRes(null);
      setLedgerError(null);
      return;
    }

    let cancelled = false;
    setLedgerLoading(true);
    setLedgerError(null);

    getOwnerPartyLedger(token, selectedParty.party_type, selectedParty.party_id)
      .then((res) => {
        if (!cancelled) {
          setLedgerRes(res.data);
        }
      })
      .catch((err) => {
        if (cancelled) return;
        onAuthError(err);
        if (err instanceof Error) {
          setLedgerError(err.message);
        } else {
          setLedgerError(strings.loadErrorTitle);
        }
      })
      .finally(() => {
        if (!cancelled) setLedgerLoading(false);
      });

    return () => {
      cancelled = true;
    };
  }, [selectedParty, token, onAuthError, strings.loadErrorTitle]);

  const parties =
    partyType === 'customer' ? data?.customers || [] : data?.suppliers || [];
  const totalAmount =
    partyType === 'customer'
      ? data?.totals?.customer_receivable
      : data?.totals?.supplier_payable;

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

      <div className="segmented" role="tablist" aria-label={strings.udhariTitle}>
        <button
          type="button"
          role="tab"
          aria-selected={partyType === 'customer'}
          className={`segmented-btn ${partyType === 'customer' ? 'active' : ''}`}
          onClick={() => onPartyTypeChange('customer')}
        >
          {strings.customersToReceive}
        </button>
        <button
          type="button"
          role="tab"
          aria-selected={partyType === 'supplier'}
          className={`segmented-btn ${partyType === 'supplier' ? 'active' : ''}`}
          onClick={() => onPartyTypeChange('supplier')}
        >
          {strings.suppliersToPay}
        </button>
      </div>

      {/* Total Receivable / Payable banner */}
      <div
        className="card"
        style={{
          background: partyType === 'customer' ? 'var(--green-bg)' : 'var(--red-bg)',
          borderColor:
            partyType === 'customer' ? 'var(--green-border)' : 'var(--red-border)',
        }}
      >
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 10,
          }}
        >
          <div>
            <div
              className="muted-label"
              style={{
                color:
                  partyType === 'customer'
                    ? 'var(--green-text)'
                    : 'var(--red-text)',
                fontWeight: 700,
              }}
            >
              {partyType === 'customer'
                ? strings.totalReceivable
                : strings.totalPayable}
            </div>
            <div
              className="hero-amount tabular-nums"
              style={{
                color:
                  partyType === 'customer'
                    ? 'var(--green-text)'
                    : 'var(--red-text)',
                marginTop: 4,
              }}
            >
              {formatINR(totalAmount, { synced: hasSnapshot })}
            </div>
          </div>
          <span
            className={`badge ${
              partyType === 'customer' ? 'badge-green' : 'badge-red'
            } tabular-nums`}
          >
            {parties.length}
          </span>
        </div>
      </div>

      <div className="search-box">
        <Search size={18} className="search-icon" />
        <input
          type="search"
          className="search-input"
          placeholder={strings.udhariSearchPlaceholder}
          value={search}
          onChange={(e) => onSearchChange(e.target.value)}
          aria-label={strings.udhariTitle}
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

      {loading && !data ? (
        <div className="card" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
          {strings.loading}
        </div>
      ) : !loading && data && !hasSnapshot ? (
        <EmptySnapshotCard lang={lang} onRefresh={onRefresh} />
      ) : parties.length === 0 && !loading ? (
        <div className="card" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
          {strings.noOutstandingParties}
        </div>
      ) : (
        <div className="list-stack">
          {parties.map((party) => {
            const isCustomer = party.party_type === 'customer';
            const waUrl = isCustomer
              ? buildUdhariWhatsAppUrl({
                  phone: party.phone,
                  customerName: party.name,
                  shopName: shopName || '',
                  amount: Math.abs(party.balance),
                  lang,
                })
              : null;

            const handleWhatsAppReminder = () => {
              if (!waUrl) return;
              void logOwnerBillShare(token, {
                bill_id: party.party_id,
                bill_no: party.name,
                amount: Math.abs(Number(party.balance || 0)),
                share_type: 'udhari_reminder',
              });
              if (typeof window !== 'undefined') {
                window.open(waUrl, '_blank', 'noopener,noreferrer');
              }
            };

            return (
              <div
                key={`${party.party_type}-${party.party_id}`}
                className="item-card"
              >
                <button
                  type="button"
                  className="party-card-top-btn"
                  onClick={() => setSelectedParty(party)}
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
                      <div className="item-title">{party.name}</div>
                      <div
                        className="muted-label"
                        style={{
                          display: 'flex',
                          flexWrap: 'wrap',
                          gap: 10,
                          marginTop: 4,
                        }}
                      >
                        {party.city && (
                          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 3 }}>
                            <MapPin size={12} />
                            {party.city}
                          </span>
                        )}
                        {party.phone && (
                          <span
                            className="tabular-nums"
                            style={{ display: 'inline-flex', alignItems: 'center', gap: 3 }}
                          >
                            <Phone size={12} />
                            {party.phone}
                          </span>
                        )}
                      </div>
                    </div>
                    <div style={{ textAlign: 'right' }}>
                      <div
                        className="tabular-nums"
                        style={{
                          fontWeight: 800,
                          fontSize: '1.02rem',
                          color: isCustomer
                            ? 'var(--green-text)'
                            : 'var(--red-text)',
                        }}
                      >
                        {formatINR(Math.abs(party.balance), { synced: true })}
                      </div>
                      <span
                        className={`badge ${
                          isCustomer ? 'badge-green' : 'badge-red'
                        }`}
                        style={{ marginTop: 4 }}
                      >
                        {party.balance_type ||
                          (isCustomer
                            ? strings.toReceiveTag
                            : strings.toPayTag)}
                      </span>
                    </div>
                  </div>
                </button>

                {isCustomer && (
                  <div
                    className="party-card-actions"
                    style={{ justifyContent: !waUrl ? 'space-between' : 'flex-end' }}
                  >
                    {!waUrl && (
                      <span className="muted-label" style={{ fontSize: '0.75rem' }}>
                        {strings.noMobileNumber}
                      </span>
                    )}
                    <button
                      type="button"
                      className="btn-whatsapp-sm"
                      disabled={!waUrl}
                      onClick={handleWhatsAppReminder}
                      aria-label={waUrl ? `${strings.whatsappReminderBtn} ${party.name}` : strings.noMobileNumber}
                    >
                      <MessageCircle size={15} />
                      <span>{strings.whatsappReminderBtn}</span>
                    </button>
                  </div>
                )}
              </div>
            );
          })}
        </div>
      )}

      {/* Party Ledger Drawer */}
      {selectedParty && (
        <div
          className="sheet-backdrop"
          role="dialog"
          aria-modal="true"
          aria-label={strings.ledgerTitle}
          onClick={(e) => {
            if (e.target === e.currentTarget) setSelectedParty(null);
          }}
        >
          <div className="sheet-panel">
            <div className="sheet-header">
              <div style={{ minWidth: 0 }}>
                <div style={{ fontWeight: 800, fontSize: '1rem' }}>
                  {selectedParty.name}
                </div>
                <div className="muted-label">
                  {strings.ledgerTitle} ·{' '}
                  {selectedParty.party_type === 'customer'
                    ? strings.toReceiveTag
                    : strings.toPayTag}
                </div>
              </div>
              <button
                type="button"
                className="icon-btn-plain"
                onClick={() => setSelectedParty(null)}
                aria-label={strings.close}
              >
                <X size={20} />
              </button>
            </div>

            <div className="sheet-body">
              <div className="card">
                <div
                  style={{
                    display: 'flex',
                    justifyContent: 'space-between',
                    alignItems: 'center',
                  }}
                >
                  <div>
                    <div className="muted-label">
                      {[selectedParty.city, selectedParty.phone]
                        .filter(Boolean)
                        .join(' · ') || strings.openingOrEntries}
                    </div>
                  </div>
                  <div
                    className="tabular-nums"
                    style={{
                      fontWeight: 800,
                      fontSize: '1.18rem',
                      color:
                        selectedParty.party_type === 'customer'
                          ? 'var(--green-text)'
                          : 'var(--red-text)',
                    }}
                  >
                    {formatINR(Math.abs(selectedParty.balance), { synced: true })}
                  </div>
                </div>
              </div>

              {ledgerLoading ? (
                <div className="card" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
                  {strings.loadingLedger}
                </div>
              ) : ledgerError ? (
                <div className="banner error">{ledgerError}</div>
              ) : !ledgerRes?.ledger || ledgerRes.ledger.length === 0 ? (
                <div className="card" style={{ textAlign: 'center', color: 'var(--text-secondary)' }}>
                  {strings.noLedgerEntries}
                </div>
              ) : (
                <div className="card" style={{ padding: '8px 10px', overflowX: 'auto' }}>
                  <table className="ledger-table">
                    <thead>
                      <tr>
                        <th>{strings.dateCol}</th>
                        <th>{strings.voucherCol}</th>
                        <th className="text-right">{strings.debitCol}</th>
                        <th className="text-right">{strings.creditCol}</th>
                        <th className="text-right">{strings.balanceCol}</th>
                      </tr>
                    </thead>
                    <tbody>
                      {ledgerRes.ledger.map((row, idx) => (
                        <tr key={`${row.voucher_no ?? idx}-${idx}`}>
                          <td className="tabular-nums" style={{ whiteSpace: 'nowrap' }}>
                            {row.date || '—'}
                          </td>
                          <td>
                            <div style={{ fontWeight: 700 }}>
                              {row.voucher_no || row.voucher_type || '—'}
                            </div>
                            {(row.voucher_type || row.description) && (
                              <div className="muted-label" style={{ fontSize: '0.7rem' }}>
                                {[row.voucher_type, row.description]
                                  .filter(Boolean)
                                  .join(' · ')}
                              </div>
                            )}
                          </td>
                          <td className="text-right tabular-nums">
                            {row.debit ? formatINR(row.debit, { synced: true }) : '—'}
                          </td>
                          <td className="text-right tabular-nums">
                            {row.credit ? formatINR(row.credit, { synced: true }) : '—'}
                          </td>
                          <td className="text-right tabular-nums" style={{ fontWeight: 700 }}>
                            {formatINR(row.balance, { synced: true })}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </div>
        </div>
      )}
    </>
  );
}
