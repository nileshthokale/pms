import { useCallback, useEffect, useRef, useState } from 'react';
import { App as CapApp } from '@capacitor/app';
import { ArrowDown, Clock, RefreshCw } from 'lucide-react';
import { AUTO_REFRESH_INTERVAL_MS, LIST_PAGE_SIZE } from './config';
import {
  ApiError,
  getOwnerBills,
  getOwnerOutstanding,
  getOwnerStatus,
  getOwnerStock,
  getOwnerSummary,
  logoutOwnerPhone,
  postOwnerLocation,
} from './services/api';
import { getDeviceTraits } from './utils/deviceInfo';
import {
  defaultLocationAdapter,
  evaluateLocationGateOnOpen,
  hasAcceptedLocationConsent,
  requestConsentAndCaptureLocation,
  setAcceptedLocationConsent,
} from './utils/location';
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
import { LocationGateScreen } from './screens/LocationGateScreen';
import { HomeScreen } from './screens/HomeScreen';
import { StockScreen } from './screens/StockScreen';
import { UdhariScreen } from './screens/UdhariScreen';
import { BillsScreen } from './screens/BillsScreen';
import { MoreScreen } from './screens/MoreScreen';

type AuthView = 'login' | 'checking' | 'pending' | 'approved' | 'revoked';
type LocationGateView = 'checking' | 'disclosure' | 'blocked' | 'granted';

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

function cachedResource<T>(cacheKey: string): ResourceState<T> {
  if (!getStoredToken()) return emptyResource<T>();
  const cached = readEndpointCache<T>(cacheKey);
  if (!cached) return emptyResource<T>();
  return {
    data: cached.data,
    loading: false,
    fromCache: true,
    cachedAt: cached.cachedAt,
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
    // Saved approved session or cached summary opens Home immediately (still verifies /owner/status in background)
    const meta = getStoredDeviceMeta();
    if (readEndpointCache<SummaryResponse>('summary') || meta?.status === 'approved') {
      return 'approved';
    }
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

  // Endpoint states (pre-hydrated synchronously from local cache for instant open)
  const [summaryState, setSummaryState] = useState<ResourceState<SummaryResponse>>(
    () => cachedResource<SummaryResponse>('summary')
  );
  const [stockState, setStockState] = useState<ResourceState<StockResponse>>(
    () => cachedResource<StockResponse>('stock_all_')
  );
  const [udhariState, setUdhariState] =
    useState<ResourceState<OutstandingResponse>>(
      () => cachedResource<OutstandingResponse>('outstanding_all_')
    );
  const [billsState, setBillsState] = useState<ResourceState<BillsResponse>>(
    () => cachedResource<BillsResponse>('bills_all_')
  );
  const [stockLoadingMore, setStockLoadingMore] = useState(false);
  const [billsLoadingMore, setBillsLoadingMore] = useState(false);
  const lastAutoRefreshRef = useRef<number>(0);
  const lastLocationSyncRef = useRef<number>(0);
  const stockCountRef = useRef<number>(LIST_PAGE_SIZE);
  const billsCountRef = useRef<number>(LIST_PAGE_SIZE);

  const [isForeground, setIsForeground] = useState<boolean>(() =>
    typeof document === 'undefined' ? true : document.visibilityState !== 'hidden'
  );
  const [nowTickMs, setNowTickMs] = useState<number>(() => Date.now());

  const [locationGate, setLocationGate] = useState<LocationGateView>(() =>
    hasAcceptedLocationConsent() ? 'checking' : 'disclosure'
  );
  const [locationBusy, setLocationBusy] = useState(false);
  const [locationError, setLocationError] = useState<string | null>(null);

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
        const resolvedStatus =
          st.status === 'approved' || st.status === 'revoked' ? st.status : 'pending';
        updateStoredDeviceMeta({
          device_id: st.device_id,
          device_name: st.device_name,
          shop_name: st.shop_name,
          status: resolvedStatus,
        });
        setDeviceMeta((prev) => ({
          device_id: st.device_id || prev?.device_id || '',
          device_name: st.device_name || prev?.device_name || '',
          shop_name: st.shop_name || prev?.shop_name || '',
          status: resolvedStatus,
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

  // Loaders (update in place when cached/previous data exists; keep data + honest offline banner on failure)
  const loadSummary = useCallback(async () => {
    if (!token) return;
    setSummaryState((prev) => (prev.data ? prev : { ...prev, loading: true, error: null }));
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
      setSummaryState((prev) => {
        if (prev.data) {
          return {
            ...prev,
            loading: false,
            fromCache: true,
            cachedAt: prev.cachedAt || prev.data.last_synced_at || new Date().toISOString(),
            error: null,
          };
        }
        return {
          ...prev,
          loading: false,
          error: err instanceof Error ? err.message : strings.loadErrorTitle,
        };
      });
    }
  }, [token, handleApiError, strings.loadErrorTitle]);

  const loadStock = useCallback(async (offset = 0, append = false) => {
    if (!token) return;
    if (append) {
      setStockLoadingMore(true);
    } else {
      setStockState((prev) => (prev.data ? prev : { ...prev, loading: true, error: null }));
    }
    const requestLimit = append
      ? LIST_PAGE_SIZE
      : Math.min(500, Math.max(LIST_PAGE_SIZE, stockCountRef.current));
    try {
      const res = await getOwnerStock(token, {
        q: debouncedStockSearch,
        filter: stockFilter,
        limit: requestLimit,
        offset,
      });
      setStockState((prev) => {
        if (append && prev.data) {
          const merged = [...prev.data.items, ...res.data.items];
          stockCountRef.current = Math.max(LIST_PAGE_SIZE, merged.length);
          return {
            data: {
              ...res.data,
              items: merged,
            },
            loading: false,
            fromCache: res.fromCache,
            cachedAt: res.cachedAt,
            error: null,
          };
        }
        stockCountRef.current = Math.max(LIST_PAGE_SIZE, res.data.items.length);
        return {
          data: res.data,
          loading: false,
          fromCache: res.fromCache,
          cachedAt: res.cachedAt,
          error: null,
        };
      });
    } catch (err) {
      if (handleApiError(err)) return;
      if (!append) {
        setStockState((prev) => {
          if (prev.data) {
            return {
              ...prev,
              loading: false,
              fromCache: true,
              cachedAt: prev.cachedAt || prev.data.last_synced_at || new Date().toISOString(),
              error: null,
            };
          }
          return {
            ...prev,
            loading: false,
            error: err instanceof Error ? err.message : strings.loadErrorTitle,
          };
        });
      }
    } finally {
      if (append) {
        setStockLoadingMore(false);
      }
    }
  }, [token, debouncedStockSearch, stockFilter, handleApiError, strings.loadErrorTitle]);

  const loadMoreStock = useCallback(() => {
    if (stockLoadingMore || stockState.loading) return;
    const currentLen = stockState.data?.items.length || 0;
    const total = stockState.data?.total || 0;
    if (currentLen >= total) return;
    void loadStock(currentLen, true);
  }, [loadStock, stockLoadingMore, stockState.loading, stockState.data]);

  const loadUdhari = useCallback(async () => {
    if (!token) return;
    setUdhariState((prev) => (prev.data ? prev : { ...prev, loading: true, error: null }));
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
      setUdhariState((prev) => {
        if (prev.data) {
          return {
            ...prev,
            loading: false,
            fromCache: true,
            cachedAt: prev.cachedAt || prev.data.last_synced_at || new Date().toISOString(),
            error: null,
          };
        }
        return {
          ...prev,
          loading: false,
          error: err instanceof Error ? err.message : strings.loadErrorTitle,
        };
      });
    }
  }, [token, debouncedUdhariSearch, handleApiError, strings.loadErrorTitle]);

  const loadBills = useCallback(async (offset = 0, append = false) => {
    if (!token) return;
    if (append) {
      setBillsLoadingMore(true);
    } else {
      setBillsState((prev) => (prev.data ? prev : { ...prev, loading: true, error: null }));
    }
    const requestLimit = append
      ? LIST_PAGE_SIZE
      : Math.min(500, Math.max(LIST_PAGE_SIZE, billsCountRef.current));
    try {
      const res = await getOwnerBills(token, {
        q: debouncedBillsSearch,
        saleType: billsSaleType,
        limit: requestLimit,
        offset,
      });
      setBillsState((prev) => {
        if (append && prev.data) {
          const merged = [...prev.data.bills, ...res.data.bills];
          billsCountRef.current = Math.max(LIST_PAGE_SIZE, merged.length);
          return {
            data: {
              ...res.data,
              bills: merged,
            },
            loading: false,
            fromCache: res.fromCache,
            cachedAt: res.cachedAt,
            error: null,
          };
        }
        billsCountRef.current = Math.max(LIST_PAGE_SIZE, res.data.bills.length);
        return {
          data: res.data,
          loading: false,
          fromCache: res.fromCache,
          cachedAt: res.cachedAt,
          error: null,
        };
      });
    } catch (err) {
      if (handleApiError(err)) return;
      if (!append) {
        setBillsState((prev) => {
          if (prev.data) {
            return {
              ...prev,
              loading: false,
              fromCache: true,
              cachedAt: prev.cachedAt || prev.data.last_synced_at || new Date().toISOString(),
              error: null,
            };
          }
          return {
            ...prev,
            loading: false,
            error: err instanceof Error ? err.message : strings.loadErrorTitle,
          };
        });
      }
    } finally {
      if (append) {
        setBillsLoadingMore(false);
      }
    }
  }, [token, debouncedBillsSearch, billsSaleType, handleApiError, strings.loadErrorTitle]);

  const loadMoreBills = useCallback(() => {
    if (billsLoadingMore || billsState.loading) return;
    const currentLen = billsState.data?.bills.length || 0;
    const total = billsState.data?.total || 0;
    if (currentLen >= total) return;
    void loadBills(currentLen, true);
  }, [loadBills, billsLoadingMore, billsState.loading, billsState.data]);

  // Fetch when approved AND location gate passes or when tab/filters change
  useEffect(() => {
    if (authView !== 'approved' || !token || locationGate !== 'granted') return;
    if (activeTab === 'home' || activeTab === 'more') {
      void loadSummary();
    }
  }, [authView, token, locationGate, activeTab, loadSummary]);

  const syncLocationOnOpen = useCallback(
    async (forcePromptIfNeeded = false) => {
      if (!token) return;
      const now = Date.now();
      if (!forcePromptIfNeeded && locationGate === 'granted' && now - lastLocationSyncRef.current < 5000) {
        return;
      }
      const outcome = await evaluateLocationGateOnOpen(defaultLocationAdapter);
      if (outcome.status === 'granted') {
        lastLocationSyncRef.current = now;
        setLocationError(null);
        setLocationGate('granted');
        const traits = await getDeviceTraits();
        void postOwnerLocation(token, {
          fix: outcome.fix,
          location_sharing: 'granted',
          source: 'open',
          traits,
        });
      } else if (outcome.status === 'needs_disclosure') {
        setLocationError(null);
        setLocationGate('disclosure');
      } else {
        setLocationError(outcome.message);
        setLocationGate('blocked');
        void postOwnerLocation(token, {
          location_sharing: outcome.reason,
          source: 'open',
        });
      }
    },
    [token, locationGate]
  );

  useEffect(() => {
    if (authView !== 'approved' || !token) return;
    void syncLocationOnOpen(true);
  }, [authView, token, syncLocationOnOpen]);

  const handleAllowLocation = async () => {
    if (!token || locationBusy) return;
    setLocationBusy(true);
    setLocationError(null);
    try {
      const outcome = await requestConsentAndCaptureLocation(defaultLocationAdapter);
      if (outcome.status === 'granted') {
        lastLocationSyncRef.current = Date.now();
        setLocationError(null);
        setLocationGate('granted');
        const traits = await getDeviceTraits();
        void postOwnerLocation(token, {
          fix: outcome.fix,
          location_sharing: 'granted',
          source: 'open',
          traits,
        });
      } else {
        setLocationError(outcome.message);
        setLocationGate('blocked');
        void postOwnerLocation(token, {
          location_sharing: outcome.reason,
          source: 'open',
        });
      }
    } finally {
      setLocationBusy(false);
    }
  };

  useEffect(() => {
    if (authView !== 'approved' || !token || locationGate !== 'granted' || activeTab !== 'stock') return;
    void loadStock();
  }, [authView, token, locationGate, activeTab, loadStock]);

  useEffect(() => {
    if (authView !== 'approved' || !token || locationGate !== 'granted' || activeTab !== 'udhari') return;
    void loadUdhari();
  }, [authView, token, locationGate, activeTab, loadUdhari]);

  useEffect(() => {
    if (authView !== 'approved' || !token || locationGate !== 'granted' || activeTab !== 'bills') return;
    void loadBills();
  }, [authView, token, locationGate, activeTab, loadBills]);

  const refreshActiveTab = useCallback(
    async (quiet = false) => {
      if (authView !== 'approved' || !token) return;
      if (!quiet) {
        // Explicit pull/button refresh checks status directly too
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
      }

      if (activeTab === 'home') await loadSummary();
      else if (activeTab === 'stock') await loadStock();
      else if (activeTab === 'udhari') await loadUdhari();
      else if (activeTab === 'bills') await loadBills();
      else if (activeTab === 'more') await loadSummary();
    },
    [
      authView,
      token,
      activeTab,
      loadSummary,
      loadStock,
      loadUdhari,
      loadBills,
      triggerRevoked,
      handleApiError,
    ]
  );

  const refreshRef = useRef(refreshActiveTab);
  useEffect(() => {
    refreshRef.current = refreshActiveTab;
  }, [refreshActiveTab]);

  // Track app foreground/background state accurately across web + Capacitor Android/iOS
  useEffect(() => {
    const onVisibility = () => {
      if (typeof document !== 'undefined') {
        setIsForeground(document.visibilityState !== 'hidden');
      }
    };
    let capListenerRemove: (() => Promise<void>) | null = null;
    try {
      void CapApp.addListener('appStateChange', ({ isActive }) => {
        setIsForeground(Boolean(isActive));
      })
        .then((handle) => {
          capListenerRemove = () => handle.remove();
        })
        .catch(() => {});
    } catch {
      // Ignore in plain web/test runtime
    }
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      document.removeEventListener('visibilitychange', onVisibility);
      if (capListenerRemove) {
        void capListenerRemove();
      }
    };
  }, []);

  // Live 1s relative-age ticker while open in foreground ("just now", "5s ago", ...)
  useEffect(() => {
    if (!isForeground || authView !== 'approved' || locationGate !== 'granted') return;
    setNowTickMs(Date.now());
    const tickId = window.setInterval(() => {
      setNowTickMs(Date.now());
    }, 1000);
    return () => window.clearInterval(tickId);
  }, [isForeground, authView, locationGate]);

  // Foreground-only 5s auto-refresh; completely paused when backgrounded/screen off; immediate refresh on foreground/online
  useEffect(() => {
    if (authView !== 'approved' || !token) return;
    const triggerAutoRefresh = (minGapMs: number, checkLocation = false) => {
      if (checkLocation) {
        void syncLocationOnOpen(false);
      }
      if (locationGate !== 'granted') return;
      const now = Date.now();
      if (now - lastAutoRefreshRef.current < minGapMs) return;
      lastAutoRefreshRef.current = now;
      void refreshRef.current(true);
    };

    if (!isForeground) {
      return;
    }

    // Resume from background or initial active mount -> refresh immediately if stale > 1s
    triggerAutoRefresh(1000, true);

    const intervalId = window.setInterval(
      () => triggerAutoRefresh(AUTO_REFRESH_INTERVAL_MS - 500, false),
      AUTO_REFRESH_INTERVAL_MS
    );
    const onFocus = () => triggerAutoRefresh(1000, true);
    const onOnline = () => triggerAutoRefresh(200, false);

    window.addEventListener('focus', onFocus);
    window.addEventListener('online', onOnline);
    return () => {
      window.clearInterval(intervalId);
      window.removeEventListener('focus', onFocus);
      window.removeEventListener('online', onOnline);
    };
  }, [authView, token, isForeground, locationGate, syncLocationOnOpen]);

  const {
    pullDistance,
    isRefreshing,
    readyToRelease,
    triggerRefresh,
    touchHandlers,
  } = usePullToRefresh({
    onRefresh: () => refreshActiveTab(false),
  });

  // Auth transitions
  const handleConnected = (resp: ConnectResponse, usedDeviceName: string) => {
    const resolvedStatus =
      resp.status === 'approved' || resp.status === 'revoked' ? resp.status : 'pending';
    const meta: StoredDeviceMeta = {
      device_id: resp.device_id,
      device_name: usedDeviceName,
      shop_name: resp.shop_name || '',
      status: resolvedStatus,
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
      status: 'approved',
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
    setAcceptedLocationConsent(false);
    setLocationGate('disclosure');
    setLocationError(null);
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

  if (authView === 'approved' && locationGate === 'checking') {
    return (
      <div className="auth-screen">
        <header className="auth-hero">
          <div style={{ fontWeight: 800, fontSize: '1.05rem' }}>
            {strings.appName}
          </div>
        </header>
        <main className="auth-body" style={{ justifyContent: 'center', alignItems: 'center' }}>
          <RefreshCw size={26} className="spin" color="var(--teal-700)" />
          <div className="muted-label">{strings.locationCheckingButton}</div>
        </main>
      </div>
    );
  }

  if (authView === 'approved' && locationGate !== 'granted') {
    return (
      <LocationGateScreen
        lang={lang}
        blocked={locationGate === 'blocked'}
        errorMessage={locationError}
        busy={locationBusy}
        onChangeLang={handleChangeLang}
        onAllowLocation={handleAllowLocation}
        onExit={() => defaultLocationAdapter.exitApp()}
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

  const syncAge = formatRelativeAge(latestSyncIso, lang, nowTickMs);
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
            nowMs={nowTickMs}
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
            loadingMore={stockLoadingMore}
            hasMore={Boolean(
              stockState.data && stockState.data.items.length < stockState.data.total
            )}
            onLoadMore={loadMoreStock}
            fromCache={stockState.fromCache}
            cachedAt={stockState.cachedAt}
            error={stockState.error}
            nowMs={nowTickMs}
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
            nowMs={nowTickMs}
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
            loadingMore={billsLoadingMore}
            hasMore={Boolean(
              billsState.data && billsState.data.bills.length < billsState.data.total
            )}
            onLoadMore={loadMoreBills}
            fromCache={billsState.fromCache}
            cachedAt={billsState.cachedAt}
            error={billsState.error}
            nowMs={nowTickMs}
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
