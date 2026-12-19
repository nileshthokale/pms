import {
  ClipboardList,
  Home,
  IndianRupee,
  MoreHorizontal,
  Package,
} from 'lucide-react';
import type { Lang, TabKey } from '../types';
import { t } from '../i18n/translations';

interface BottomNavProps {
  activeTab: TabKey;
  onSelect: (tab: TabKey) => void;
  lang: Lang;
}

export function BottomNav({ activeTab, onSelect, lang }: BottomNavProps) {
  const strings = t(lang);

  const items: Array<{ key: TabKey; label: string; Icon: typeof Home }> = [
    { key: 'home', label: strings.navHome, Icon: Home },
    { key: 'stock', label: strings.navStock, Icon: Package },
    { key: 'udhari', label: strings.navUdhari, Icon: IndianRupee },
    { key: 'bills', label: strings.navBills, Icon: ClipboardList },
    { key: 'more', label: strings.navMore, Icon: MoreHorizontal },
  ];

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
            <Icon size={20} strokeWidth={isActive ? 2.4 : 1.9} />
            <span>{label}</span>
          </button>
        );
      })}
    </nav>
  );
}
