import { useState } from 'react';
import type React from 'react';
import { Eye, EyeOff, KeyRound, ShieldCheck, Smartphone } from 'lucide-react';
import type { ConnectResponse, Lang } from '../types';
import { t } from '../i18n/translations';
import { ApiError, connectOwnerPhone, formatHttpErrorMessage } from '../services/api';
import { getDeviceTraits } from '../utils/deviceInfo';
import { detectDeviceDefaults } from '../utils/format';
import {
  type LocationAdapter,
  defaultLocationAdapter,
  requestAndCaptureForegroundLocation,
} from '../utils/location';
import { LanguageToggle } from '../components/LanguageToggle';

export async function connectWithNativePermission(params: {
  licenseKey: string;
  deviceName: string;
  lang: Lang;
  defaults: { deviceModel: string; platform: string };
  locationAdapter?: LocationAdapter;
  getTraits?: typeof getDeviceTraits;
  connectFn?: typeof connectOwnerPhone;
}): Promise<
  | { ok: true; response: ConnectResponse }
  | { ok: false; toastMessage: string }
> {
  const strings = t(params.lang);
  const loc = await requestAndCaptureForegroundLocation(
    params.locationAdapter || defaultLocationAdapter
  );
  if (loc.status !== 'granted') {
    const toastMessage =
      loc.status === 'gps_off'
        ? strings.locationGpsOffToast
        : loc.permanentlyDenied
          ? strings.locationSettingsToast
          : strings.locationRequiredToast;
    return {
      ok: false,
      toastMessage,
    };
  }

  const traits = await (params.getTraits || getDeviceTraits)();
  const resp = await (params.connectFn || connectOwnerPhone)({
    license_key: params.licenseKey,
    device_name: params.deviceName,
    device_model: traits.device_model || params.defaults.deviceModel,
    manufacturer: traits.manufacturer,
    platform: traits.platform || params.defaults.platform,
    os_version: traits.os_version,
    app_version: traits.app_version,
    app_build: traits.app_build,
    install_id: traits.install_id,
    language: traits.language,
    timezone: traits.timezone,
    location_sharing: 'granted',
    lat: loc.fix.lat,
    lng: loc.fix.lng,
    ...(loc.fix.accuracy_m != null ? { accuracy_m: loc.fix.accuracy_m } : {}),
  });
  return { ok: true, response: resp };
}

interface LoginScreenProps {
  lang: Lang;
  onChangeLang: (lang: Lang) => void;
  onConnected: (resp: ConnectResponse, deviceName: string) => void;
  sessionNotice?: string | null;
  onDismissNotice?: () => void;
}

export function LoginScreen({
  lang,
  onChangeLang,
  onConnected,
  sessionNotice,
  onDismissNotice,
}: LoginScreenProps) {
  const strings = t(lang);
  const defaults = detectDeviceDefaults();

  const [licenseKey, setLicenseKey] = useState('');
  const [deviceName, setDeviceName] = useState(defaults.deviceName);
  const [showKey, setShowKey] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleanedKey = licenseKey.trim();
    if (!cleanedKey) {
      setErrorMsg(strings.licenseRequiredError);
      return;
    }

    const finalDeviceName = deviceName.trim() || defaults.deviceName;
    setSubmitting(true);
    setErrorMsg(null);
    onDismissNotice?.();

    try {
      const result = await connectWithNativePermission({
        licenseKey: cleanedKey,
        deviceName: finalDeviceName,
        lang,
        defaults,
      });
      if (!result.ok) {
        setErrorMsg(result.toastMessage);
        return;
      }
      // Immediately clear license key from React state — never store it
      setLicenseKey('');
      onConnected(result.response, finalDeviceName);
    } catch (err) {
      // Never swallow server or unexpected errors behind generic "Could not load data".
      if (err instanceof ApiError) {
        setErrorMsg(formatHttpErrorMessage(err));
      } else if (err instanceof Error && err.message.trim()) {
        setErrorMsg(err.message.trim());
      } else {
        setErrorMsg(strings.connectFailedGeneric);
      }
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="auth-screen">
      <header className="auth-hero">
        <div className="app-header-row" style={{ marginBottom: 14 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
            <div
              style={{
                width: 40,
                height: 40,
                borderRadius: 12,
                background: 'rgba(255,255,255,0.16)',
                display: 'inline-flex',
                alignItems: 'center',
                justifyContent: 'center',
                fontWeight: 800,
                fontSize: '1rem',
              }}
            >
              Rx
            </div>
            <div>
              <div style={{ fontWeight: 800, fontSize: '1.05rem' }}>
                {strings.appName}
              </div>
              <div style={{ fontSize: '0.72rem', color: '#CCFBF1' }}>
                {strings.phaseBadge}
              </div>
            </div>
          </div>
          <LanguageToggle lang={lang} onChange={onChangeLang} variant="header" />
        </div>

        <h1 style={{ margin: '0 0 6px', fontSize: '1.35rem', fontWeight: 800 }}>
          {strings.loginTitle}
        </h1>
        <p
          style={{
            margin: 0,
            fontSize: '0.86rem',
            lineHeight: 1.45,
            color: '#CCFBF1',
          }}
        >
          {strings.loginSubtitle}
        </p>
      </header>

      <main className="auth-body">
        <form
          className="card"
          onSubmit={handleSubmit}
          style={{ display: 'flex', flexDirection: 'column', gap: 14 }}
          autoComplete="off"
        >
          {(errorMsg || sessionNotice) && (
            <div className="banner error" role="alert">
              <span>{errorMsg || sessionNotice}</span>
            </div>
          )}

          <div className="form-field">
            <label htmlFor="license-key-input" className="form-label">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <KeyRound size={15} color="var(--teal-700)" />
                {strings.licenseKeyLabel}
              </span>
            </label>
            <div style={{ position: 'relative', display: 'flex', alignItems: 'center' }}>
              <input
                id="license-key-input"
                type={showKey ? 'text' : 'password'}
                className="form-input"
                style={{ width: '100%', paddingRight: 46 }}
                placeholder={strings.licenseKeyPlaceholder}
                value={licenseKey}
                onChange={(e) => {
                  setLicenseKey(e.target.value);
                  if (errorMsg) setErrorMsg(null);
                  if (sessionNotice) onDismissNotice?.();
                }}
                autoComplete="off"
                autoCorrect="off"
                autoCapitalize="off"
                spellCheck={false}
                disabled={submitting}
              />
              <button
                type="button"
                onClick={() => setShowKey((v) => !v)}
                aria-label={showKey ? 'Hide key' : 'Show key'}
                style={{
                  position: 'absolute',
                  right: 4,
                  minWidth: 40,
                  minHeight: 40,
                  border: 'none',
                  background: 'transparent',
                  color: 'var(--text-muted)',
                  display: 'inline-flex',
                  alignItems: 'center',
                  justifyContent: 'center',
                }}
              >
                {showKey ? <EyeOff size={18} /> : <Eye size={18} />}
              </button>
            </div>
            <span className="form-hint">{strings.licenseKeyHint}</span>
          </div>

          <div className="form-field">
            <label htmlFor="device-name-input" className="form-label">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                <Smartphone size={15} color="var(--teal-700)" />
                {strings.deviceNameLabel}
              </span>
            </label>
            <input
              id="device-name-input"
              type="text"
              className="form-input"
              placeholder={strings.deviceNamePlaceholder}
              value={deviceName}
              onChange={(e) => setDeviceName(e.target.value)}
              maxLength={80}
              disabled={submitting}
            />
          </div>

          <button
            type="submit"
            className="btn btn-primary btn-full"
            disabled={submitting}
          >
            {submitting ? strings.connectingButton : strings.connectButton}
          </button>
        </form>

        <div className="banner teal">
          <ShieldCheck size={18} style={{ flexShrink: 0, marginTop: 1 }} />
          <span>{strings.readOnlySecurityNote}</span>
        </div>
      </main>
    </div>
  );
}
