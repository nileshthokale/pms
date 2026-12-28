import {
  BarChart3,
  Bell,
  Home,
  MoreHorizontal,
  Package,
} from 'lucide-react';
import type { Lang, TabKey } from '../types';
import { t } from '../i18n/translations';

interface BottomNavProps {
  activeTab: TabKey;
  onSelect: (tab: TabKey) => void;
  lang: Lang;
  alertBadgeCount?: number;
}

export function BottomNav({
  activeTab,
  onSelect,
  lang,
  alertBadgeCount = 0,
}: BottomNavProps) {
  const strings = t(lang);

  const items: Array<{ key: TabKey; label: string; Icon: typeof Home }> = [
    { key: 'home', label: strings.navHome, Icon: Home },
    { key: 'alerts', label: strings.navAlerts, Icon: Bell },
    { key: 'stock', label: strings.navStock, Icon: Package },
    { key: 'reports', label: strings.navReports, Icon: BarChart3 },
    { key: 'more', label: strings.navMore, Icon: MoreHorizontal },
  ];

  const badgeText =
    alertBadgeCount > 99 ? '99+' : alertBadgeCount > 0 ? String(alertBadgeCount) : null;

  return (
    <nav className="bottom-nav" aria-label="Main navigation">
      {items.map(({ key, label, Icon }) => {
        const isActive = activeTab === key;
        return (
          <button
            key={key}
            type="button"
            className={`bottom-nav-btn ${isActive ? 'active' : ''}`}
            onClick={() => onSelect(key)}
            aria-current={isActive ? 'page' : undefined}
          >
            <span className="nav-icon-wrap">
              <Icon size={20} strokeWidth={isActive ? 2.4 : 1.9} />
              {key === 'alerts' && badgeText && (
                <span className="nav-badge-dot tabular-nums">{badgeText}</span>
              )}
            </span>
            <span>{label}</span>
          </button>
        );
      })}
    </nav>
  );
}
