import { ShieldAlert } from 'lucide-react';
import type { Lang } from '../types';
import { t } from '../i18n/translations';
import { LanguageToggle } from '../components/LanguageToggle';

interface RevokedScreenProps {
  lang: Lang;
  onChangeLang: (lang: Lang) => void;
  reason?: string | null;
  isExpired?: boolean;
  onReconnect: () => void;
}

export function RevokedScreen({
  lang,
  onChangeLang,
  reason,
  isExpired,
  onReconnect,
}: RevokedScreenProps) {
  const strings = t(lang);
  const title = isExpired
    ? strings.licenseExpiredTitle
    : strings.accessRevokedTitle;

  return (
    <div className="auth-screen">
      <header className="auth-hero">
        <div className="app-header-row" style={{ marginBottom: 12 }}>
          <div style={{ fontWeight: 800, fontSize: '1.02rem' }}>
            {strings.appName}
          </div>
          <LanguageToggle lang={lang} onChange={onChangeLang} variant="header" />
        </div>
        <h1 style={{ margin: 0, fontSize: '1.25rem', fontWeight: 800 }}>
          {title}
        </h1>
      </header>

      <main className="auth-body">
        <div className="card" style={{ borderColor: 'var(--red-border)', background: 'var(--red-bg)' }}>
          <div style={{ display: 'flex', gap: 12, alignItems: 'flex-start' }}>
            <ShieldAlert size={26} color="var(--red-text)" style={{ flexShrink: 0 }} />
            <div style={{ color: 'var(--red-text)', fontSize: '0.9rem', lineHeight: 1.5 }}>
              <div style={{ fontWeight: 800, marginBottom: 4 }}>{title}</div>
              <div>{reason || strings.defaultRevokedReason}</div>
            </div>
          </div>
        </div>

        <button
          type="button"
          className="btn btn-primary btn-full"
          onClick={onReconnect}
        >
          {strings.reconnectButton}
        </button>
      </main>
    </div>
  );
}
