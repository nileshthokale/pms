import { useCallback, useEffect, useRef, useState } from 'react';
import { ArrowDown, Clock, RefreshCw } from 'lucide-react';
import {
  ApiError,
  getOwnerBills,
  getOwnerOutstanding,
  getOwnerStatus,
  getOwnerStock,
  getOwnerSummary,
  logoutOwnerPhone,
} from './services/api';
import type {
  BillsResponse,
  ConnectResponse,
  Lang,
  OutstandingResponse,
  OwnerStatusResponse,
  PartyType,
  StockFilter,
  StockResponse,
  StoredDeviceMeta,
  SummaryResponse,
  TabKey,
} from './types';
import { t } from './i18n/translations';
import { formatRelativeAge } from './utils/format';
import {
  clearAuthAndCache,
  clearEndpointCaches,
  getStoredDeviceMeta,
  getStoredLang,
  getStoredToken,
  readEndpointCache,
  setStoredLang,
  setStoredSession,
  updateStoredDeviceMeta,
} from './utils/storage';
import { usePullToRefresh } from './hooks/usePullToRefresh';
import { BottomNav } from './components/BottomNav';
import { LoginScreen } from './screens/LoginScreen';
import { PendingScreen } from './screens/PendingScreen';
import { RevokedScreen } from './screens/RevokedScreen';
import { HomeScreen } from './screens/HomeScreen';
import { StockScreen } from './screens/StockScreen';
import { UdhariScreen } from './screens/UdhariScreen';
import { BillsScreen } from './screens/BillsScreen';
import { MoreScreen } from './screens/MoreScreen';

type AuthView = 'login' | 'checking' | 'pending' | 'approved' | 'revoked';

interface ResourceState<T> {
  data: T | null;
  loading: boolean;
  fromCache: boolean;
  cachedAt: string | null;
  error: string | null;
}

function emptyResource<T>(): ResourceState<T> {
  return {
    data: null,
    loading: false,
    fromCache: false,
    cachedAt: null,
    error: null,
  };
}

export function App() {
  const [lang, setLang] = useState<Lang>(() => getStoredLang());
  const strings = t(lang);

  const [token, setToken] = useState<string | null>(() => getStoredToken());
  const [deviceMeta, setDeviceMeta] = useState<StoredDeviceMeta | null>(() =>
    getStoredDeviceMeta()
  );

  const [authView, setAuthView] = useState<AuthView>(() => {
    const initialToken = getStoredToken();
    if (!initialToken) return 'login';
    // If summary cache already exists, open approved immediately (still verifies /owner/status in background)
    if (readEndpointCache<SummaryResponse>('summary')) return 'approved';
    return 'checking';
  });

  const [revokedInfo, setRevokedInfo] = useState<{
    reason: string | null;
    isExpired: boolean;
  }>({ reason: null, isExpired: false });

  const [activeTab, setActiveTab] = useState<TabKey>('home');

  // Screen filters & searches
  const [stockSearch, setStockSearch] = useState('');
  const [debouncedStockSearch, setDebouncedStockSearch] = useState('');
  const [stockFilter, setStockFilter] = useState<StockFilter>('all');

  const [udhariType, setUdhariType] = useState<PartyType>('customer');
  const [udhariSearch, setUdhariSearch] = useState('');
  const [debouncedUdhariSearch, setDebouncedUdhariSearch] = useState('');

  const [billsSearch, setBillsSearch] = useState('');
  const [debouncedBillsSearch, setDebouncedBillsSearch] = useState('');
  const [billsSaleType, setBillsSaleType] = useState<'all' | 'Cash' | 'Credit'>(
    'all'
  );

  // Endpoint states
  const [summaryState, setSummaryState] = useState<ResourceState<SummaryResponse>>(
    () => emptyResource()
  );
  const [stockState, setStockState] = useState<ResourceState<StockResponse>>(
    () => emptyResource()
  );
  const [udhariState, setUdhariState] =
    useState<ResourceState<OutstandingResponse>>(() => emptyResource());
  const [billsState, setBillsState] = useState<ResourceState<BillsResponse>>(
    () => emptyResource()
  );

  const scrollContainerRef = useRef<HTMLElement | null>(null);

  const handleChangeLang = useCallback((nextLang: Lang) => {
    setLang(nextLang);
    setStoredLang(nextLang);
  }, []);

  const resetAllDataState = useCallback(() => {
    setSummaryState(emptyResource());
    setStockState(emptyResource());
    setUdhariState(emptyResource());
    setBillsState(emptyResource());
    setActiveTab('home');
  }, []);

  const triggerRevoked = useCallback(
    (reason: string | null, isExpired = false) => {
      clearEndpointCaches();
      resetAllDataState();
      setRevokedInfo({ reason, isExpired });
      setAuthView('revoked');
    },
    [resetAllDataState]
  );

  const handleApiError = useCallback(
    (err: unknown): boolean => {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        triggerRevoked(err.message, err.kind === 'expired');
        return true;
      }
      return false;
    },
    [triggerRevoked]
  );

  // Verify stored token on boot
  useEffect(() => {
    if (!token) {
      setAuthView('login');
      return;
    }

    let cancelled = false;
    getOwnerStatus(token)
      .then((st) => {
        if (cancelled) return;
        updateStoredDeviceMeta({
          device_id: st.device_id,
          device_name: st.device_name,
          shop_name: st.shop_name,
        });
        setDeviceMeta((prev) => ({
          device_id: st.device_id || prev?.device_id || '',
          device_name: st.device_name || prev?.device_name || '',
          shop_name: st.shop_name || prev?.shop_name || '',
        }));

        if (!st.license_valid) {
          triggerRevoked(
            st.reason || null,
            (st.license_status || '').toUpperCase() === 'EXPIRED'
          );
        } else if (st.status === 'approved') {
          setAuthView('approved');
        } else if (st.status === 'revoked') {
          triggerRevoked(st.reason || null, false);
        } else {
          setAuthView('pending');
        }
      })
      .catch((err) => {
        if (cancelled) return;
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          triggerRevoked(err.message, err.kind === 'expired');
          return;
        }
        // If no summary cache was loaded yet, fall back to pending screen so user sees Retry/Cancel controls
        setAuthView((curr) => (curr === 'checking' ? 'pending' : curr));
      });

    return () => {
      cancelled = true;
    };
  }, [token, triggerRevoked]);

  // Debounce searches
  useEffect(() => {
    const id = window.setTimeout(() => setDebouncedStockSearch(stockSearch), 220);
    return () => window.clearTimeout(id);
  }, [stockSearch]);

  useEffect(() => {
    const id = window.setTimeout(() => setDebouncedUdhariSearch(udhariSearch), 220);
    return () => window.clearTimeout(id);
  }, [udhariSearch]);

  useEffect(() => {
    const id = window.setTimeout(() => setDebouncedBillsSearch(billsSearch), 220);
    return () => window.clearTimeout(id);
  }, [billsSearch]);

  // Loaders
  const loadSummary = useCallback(async () => {
    if (!token) return;
    setSummaryState((prev) => ({ ...prev, loading: true, error: null }));
    try {
      const res = await getOwnerSummary(token);
      setSummaryState({
        data: res.data,
        loading: false,
        fromCache: res.fromCache,
        cachedAt: res.cachedAt,
        error: null,
      });
      if (res.data.shop?.name) {
        updateStoredDeviceMeta({ shop_name: res.data.shop.name });
      }
    } catch (err) {
      if (handleApiError(err)) return;
      setSummaryState((prev) => ({
        ...prev,
        loading: false,
        error: err instanceof Error ? err.message : strings.loadErrorTitle,
      }));
    }
  }, [token, handleApiError, strings.loadErrorTitle]);

  const loadStock = useCallback(async () => {
    if (!token) return;
    setStockState((prev) => ({ ...prev, loading: true, error: null }));
    try {
      const res = await getOwnerStock(token, {
        q: debouncedStockSearch,
        filter: stockFilter,
      });
      setStockState({
        data: res.data,
        loading: false,
        fromCache: res.fromCache,
        cachedAt: res.cachedAt,
        error: null,
      });
    } catch (err) {
      if (handleApiError(err)) return;
      setStockState((prev) => ({
        ...prev,
        loading: false,
        error: err instanceof Error ? err.message : strings.loadErrorTitle,
      }));
    }
  }, [token, debouncedStockSearch, stockFilter, handleApiError, strings.loadErrorTitle]);

  const loadUdhari = useCallback(async () => {
    if (!token) return;
    setUdhariState((prev) => ({ ...prev, loading: true, error: null }));
    try {
      const res = await getOwnerOutstanding(token, {
        type: 'all',
        q: debouncedUdhariSearch,
      });
      setUdhariState({
        data: res.data,
        loading: false,
        fromCache: res.fromCache,
        cachedAt: res.cachedAt,
        error: null,
      });
    } catch (err) {
      if (handleApiError(err)) return;
      setUdhariState((prev) => ({
        ...prev,
        loading: false,
        error: err instanceof Error ? err.message : strings.loadErrorTitle,
      }));
    }
  }, [token, debouncedUdhariSearch, handleApiError, strings.loadErrorTitle]);

  const loadBills = useCallback(async () => {
    if (!token) return;
    setBillsState((prev) => ({ ...prev, loading: true, error: null }));
    try {
      const res = await getOwnerBills(token, {
        q: debouncedBillsSearch,
        saleType: billsSaleType,
      });
      setBillsState({
        data: res.data,
        loading: false,
        fromCache: res.fromCache,
        cachedAt: res.cachedAt,
        error: null,
      });
    } catch (err) {
      if (handleApiError(err)) return;
      setBillsState((prev) => ({
        ...prev,
        loading: false,
        error: err instanceof Error ? err.message : strings.loadErrorTitle,
      }));
    }
  }, [token, debouncedBillsSearch, billsSaleType, handleApiError, strings.loadErrorTitle]);

  // Fetch when approved or when tab/filters change
  useEffect(() => {
    if (authView !== 'approved' || !token) return;
    if (activeTab === 'home' || activeTab === 'more') {
      void loadSummary();
    }
  }, [authView, token, activeTab, loadSummary]);

  useEffect(() => {
    if (authView !== 'approved' || !token || activeTab !== 'stock') return;
    void loadStock();
  }, [authView, token, activeTab, loadStock]);

  useEffect(() => {
    if (authView !== 'approved' || !token || activeTab !== 'udhari') return;
    void loadUdhari();
  }, [authView, token, activeTab, loadUdhari]);

  useEffect(() => {
    if (authView !== 'approved' || !token || activeTab !== 'bills') return;
    void loadBills();
  }, [authView, token, activeTab, loadBills]);

  const refreshActiveTab = useCallback(async () => {
    if (authView !== 'approved' || !token) return;
    // Also verify status isn't revoked
    try {
      const st = await getOwnerStatus(token);
      if (!st.license_valid || st.status === 'revoked') {
        triggerRevoked(
          st.reason || null,
          (st.license_status || '').toUpperCase() === 'EXPIRED'
        );
        return;
      }
    } catch (err) {
      if (handleApiError(err)) return;
    }

    if (activeTab === 'home') await loadSummary();
    else if (activeTab === 'stock') await loadStock();
    else if (activeTab === 'udhari') await loadUdhari();
    else if (activeTab === 'bills') await loadBills();
    else if (activeTab === 'more') await loadSummary();
  }, [
    authView,
    token,
    activeTab,
    loadSummary,
    loadStock,
    loadUdhari,
    loadBills,
    triggerRevoked,
    handleApiError,
  ]);

  const {
    pullDistance,
    isRefreshing,
    readyToRelease,
    triggerRefresh,
    touchHandlers,
  } = usePullToRefresh({
    onRefresh: refreshActiveTab,
  });

  // Auth transitions
  const handleConnected = (resp: ConnectResponse, usedDeviceName: string) => {
    const meta: StoredDeviceMeta = {
      device_id: resp.device_id,
      device_name: usedDeviceName,
      shop_name: resp.shop_name || '',
    };
    setStoredSession(resp.mobile_token, meta);
    setToken(resp.mobile_token);
    setDeviceMeta(meta);
    if (resp.status === 'approved') {
      setAuthView('approved');
    } else if (resp.status === 'revoked') {
      triggerRevoked(resp.message || null, false);
    } else {
      setAuthView('pending');
    }
  };

  const handlePendingApproved = (st: OwnerStatusResponse) => {
    const meta: StoredDeviceMeta = {
      device_id: st.device_id || deviceMeta?.device_id || '',
      device_name: st.device_name || deviceMeta?.device_name || '',
      shop_name: st.shop_name || deviceMeta?.shop_name || '',
    };
    updateStoredDeviceMeta(meta);
    setDeviceMeta(meta);
    setAuthView('approved');
  };

  const handleLogout = async () => {
    const currentToken = token;
    if (currentToken) {
      await logoutOwnerPhone(currentToken);
    }
    clearAuthAndCache();
    setToken(null);
    setDeviceMeta(null);
    resetAllDataState();
    setRevokedInfo({ reason: null, isExpired: false });
    setAuthView('login');
  };

  const handleTabSelect = (tab: TabKey) => {
    setActiveTab(tab);
    if (scrollContainerRef.current) {
      scrollContainerRef.current.scrollTop = 0;
    }
  };

  if (authView === 'login') {
    return (
      <LoginScreen
        lang={lang}
        onChangeLang={handleChangeLang}
        onConnected={handleConnected}
      />
    );
  }

  if (authView === 'checking') {
    return (
      <div className="auth-screen">
        <header className="auth-hero">
          <div style={{ fontWeight: 800, fontSize: '1.05rem' }}>
            {strings.appName}
          </div>
        </header>
        <main className="auth-body" style={{ justifyContent: 'center', alignItems: 'center' }}>
          <RefreshCw size={26} className="spin" color="var(--teal-700)" />
          <div className="muted-label">{strings.checkingStatus}</div>
        </main>
      </div>
    );
  }

  if (authView === 'pending' && token) {
    return (
      <PendingScreen
        token={token}
        shopName={deviceMeta?.shop_name || ''}
        deviceName={deviceMeta?.device_name || ''}
        lang={lang}
        onChangeLang={handleChangeLang}
        onApproved={handlePendingApproved}
        onRevoked={(reason, isExpired) => triggerRevoked(reason, isExpired)}
        onCancel={() => void handleLogout()}
      />
    );
  }

  if (authView === 'revoked') {
    return (
      <RevokedScreen
        lang={lang}
        onChangeLang={handleChangeLang}
        reason={revokedInfo.reason}
        isExpired={revokedInfo.isExpired}
        onReconnect={() => void handleLogout()}
      />
    );
  }

  const shopProfile = summaryState.data?.shop;
  const shopTitle =
    shopProfile?.name || deviceMeta?.shop_name || strings.appName;
  const latestSyncIso =
    summaryState.data?.last_synced_at ||
    stockState.data?.last_synced_at ||
    udhariState.data?.last_synced_at ||
    billsState.data?.last_synced_at ||
    null;

  const syncAge = formatRelativeAge(latestSyncIso, lang);
  const currentTabTitle: Record<TabKey, string> = {
    home: shopTitle,
    stock: `${shopTitle} · ${strings.navStock}`,
    udhari: `${shopTitle} · ${strings.navUdhari}`,
    bills: `${shopTitle} · ${strings.navBills}`,
    more: `${shopTitle} · ${strings.navMore}`,
  };

  return (
    <div className="app-frame">
      <header className="app-header">
        <div className="app-header-row">
          <div className="app-header-title-wrap">
            <h1 className="app-header-title">{currentTabTitle[activeTab]}</h1>
            <div className="app-header-sub">
              <span className="header-sync-pill tabular-nums">
                <Clock size={12} />
                {syncAge
                  ? `${strings.lastSynced}: ${syncAge}`
                  : strings.neverSynced}
              </span>
            </div>
          </div>

          <button
            type="button"
            className="icon-btn-header"
            onClick={() => void triggerRefresh()}
            disabled={isRefreshing}
            aria-label={strings.refresh}
          >
            <RefreshCw size={16} className={isRefreshing ? 'spin' : ''} />
            <span>{isRefreshing ? strings.refreshing : strings.refresh}</span>
          </button>
        </div>
      </header>

      <main
        ref={scrollContainerRef}
        className="app-scroll-content"
        {...touchHandlers}
      >
        {/* Pull-to-refresh feedback */}
        <div
          className="pull-indicator"
          style={{
            height: isRefreshing ? 36 : pullDistance > 8 ? pullDistance * 0.65 : 0,
            opacity: isRefreshing || pullDistance > 8 ? 1 : 0,
          }}
          aria-live="polite"
        >
          {isRefreshing ? (
            <>
              <RefreshCw size={16} className="spin" />
              <span>{strings.refreshing}</span>
            </>
          ) : (
            <>
              <ArrowDown
                size={16}
                style={{
                  transform: readyToRelease ? 'rotate(180deg)' : 'rotate(0deg)',
                  transition: 'transform 0.15s ease',
                }}
              />
              <span>
                {readyToRelease ? strings.releaseToRefresh : strings.pullToRefresh}
              </span>
            </>
          )}
        </div>

        {activeTab === 'home' && (
          <HomeScreen
            lang={lang}
            data={summaryState.data}
            loading={summaryState.loading}
            fromCache={summaryState.fromCache}
            cachedAt={summaryState.cachedAt}
            error={summaryState.error}
            onRefresh={() => void triggerRefresh()}
            onOpenStockFilter={(f) => {
              setStockFilter(f);
              handleTabSelect('stock');
            }}
            onOpenUdhari={(type) => {
              setUdhariType(type);
              handleTabSelect('udhari');
            }}
          />
        )}

        {activeTab === 'stock' && (
          <StockScreen
            lang={lang}
            search={stockSearch}
            onSearchChange={setStockSearch}
            filter={stockFilter}
            onFilterChange={setStockFilter}
            data={stockState.data}
            loading={stockState.loading}
            fromCache={stockState.fromCache}
            cachedAt={stockState.cachedAt}
            error={stockState.error}
            onRefresh={() => void triggerRefresh()}
          />
        )}

        {activeTab === 'udhari' && token && (
          <UdhariScreen
            lang={lang}
            token={token}
            partyType={udhariType}
            onPartyTypeChange={setUdhariType}
            search={udhariSearch}
            onSearchChange={setUdhariSearch}
            data={udhariState.data}
            loading={udhariState.loading}
            fromCache={udhariState.fromCache}
            cachedAt={udhariState.cachedAt}
            error={udhariState.error}
            onRefresh={() => void triggerRefresh()}
            onAuthError={handleApiError}
          />
        )}

        {activeTab === 'bills' && token && (
          <BillsScreen
            lang={lang}
            token={token}
            shop={shopProfile}
            search={billsSearch}
            onSearchChange={setBillsSearch}
            saleType={billsSaleType}
            onSaleTypeChange={setBillsSaleType}
            data={billsState.data}
            loading={billsState.loading}
            fromCache={billsState.fromCache}
            cachedAt={billsState.cachedAt}
            error={billsState.error}
            onRefresh={() => void triggerRefresh()}
            onAuthError={handleApiError}
          />
        )}

        {activeTab === 'more' && (
          <MoreScreen
            lang={lang}
            onChangeLang={handleChangeLang}
            shop={shopProfile}
            hasSnapshot={Boolean(summaryState.data?.has_snapshot)}
            lastSyncedAt={latestSyncIso}
            deviceMeta={deviceMeta}
            onLogout={handleLogout}
          />
        )}
      </main>

      <BottomNav
        activeTab={activeTab}
        onSelect={handleTabSelect}
        lang={lang}
      />
    </div>
  );
}

export default App;
