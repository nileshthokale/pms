import type { Lang } from '../types';
import { t } from '../i18n/translations';

interface LanguageToggleProps {
  lang: Lang;
  onChange: (lang: Lang) => void;
  variant?: 'header' | 'light';
}

export function LanguageToggle({
  lang,
  onChange,
  variant = 'light',
}: LanguageToggleProps) {
  const strings = t(lang);
  return (
    <div
      className={`lang-toggle ${variant === 'light' ? 'light' : ''}`}
      role="group"
      aria-label={strings.languageLabel}
    >
      <button
        type="button"
        className={`lang-opt ${lang === 'en' ? 'active' : ''}`}
        onClick={() => onChange('en')}
        aria-pressed={lang === 'en'}
      >
        EN
      </button>
      <button
        type="button"
        className={`lang-opt ${lang === 'mr' ? 'active' : ''}`}
        onClick={() => onChange('mr')}
        aria-pressed={lang === 'mr'}
      >
        मराठी
      </button>
    </div>
  );
}
