import { useState } from 'react';
import { LogOut, MapPin, ShieldAlert } from 'lucide-react';
import type { Lang } from '../types';
import { t } from '../i18n/translations';
import { LanguageToggle } from '../components/LanguageToggle';

interface LocationGateScreenProps {
  lang: Lang;
  blocked: boolean;
  errorMessage: string | null;
  busy: boolean;
  onChangeLang: (lang: Lang) => void;
  onAllowLocation: () => Promise<void> | void;
  onExit: () => Promise<boolean> | boolean | void;
}

export function LocationGateScreen({
  lang,
  blocked,
  errorMessage,
  busy,
  onChangeLang,
  onAllowLocation,
  onExit,
}: LocationGateScreenProps) {
  const strings = t(lang);
  const [exitedNotice, setExitedNotice] = useState(false);

  const handleExit = async () => {
    const exitedNative = await onExit();
    if (!exitedNative) {
      setExitedNotice(true);
    }
  };

  return (
    <div className="auth-screen">
      <header className="auth-hero">
        <div className="app-header-row" style={{ marginBottom: 12 }}>
          <div style={{ fontWeight: 800, fontSize: '1.02rem' }}>
            {strings.appName}
          </div>
          <LanguageToggle lang={lang} onChange={onChangeLang} variant="header" />
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          {blocked ? <ShieldAlert size={26} /> : <MapPin size={26} />}
          <h1 style={{ margin: 0, fontSize: '1.25rem', fontWeight: 800 }}>
            {blocked ? strings.locationBlockedTitle : strings.locationTitle}
          </h1>
        </div>
      </header>

      <main className="auth-body">
        <div className="card">
          <p
            style={{
              margin: '0 0 12px',
              fontSize: '0.96rem',
              lineHeight: 1.55,
              color: 'var(--text)',
            }}
          >
            {strings.locationDisclosureText}
          </p>

          {(blocked || errorMessage) && (
            <div
              className="alert-banner error"
              role="alert"
              style={{ marginBottom: 14 }}
            >
              {errorMessage || strings.locationBlockedHint}
            </div>
          )}

          {exitedNotice && (
            <div className="alert-banner warn" style={{ marginBottom: 14 }}>
              {strings.locationExitHint}
            </div>
          )}

          <div className="btn-stack">
            <button
              type="button"
              className="btn btn-primary"
              onClick={() => void onAllowLocation()}
              disabled={busy}
            >
              <MapPin size={18} />
              {busy ? strings.locationCheckingButton : strings.locationAllowButton}
            </button>

            <button
              type="button"
              className="btn btn-outline"
              onClick={() => void handleExit()}
              disabled={busy}
            >
              <LogOut size={17} />
              {strings.locationExitButton}
            </button>
          </div>
        </div>
      </main>
    </div>
  );
}
