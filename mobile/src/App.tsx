import { useCallback, useEffect, useRef, useState } from 'react';
import { App as CapApp } from '@capacitor/app';
import { ArrowDown, Clock, RefreshCw } from 'lucide-react';
import { AUTO_REFRESH_INTERVAL_MS, LIST_PAGE_SIZE } from './config';
import {
  ApiError,
  formatHttpErrorMessage,
  getOwnerAlerts,
  getOwnerBills,
  getOwnerOutstanding,
  getOwnerReports,
  getOwnerStatus,
  getOwnerStock,
  getOwnerSummary,
  logoutOwnerPhone,
  postOwnerLocation,
} from './services/api';
import { getDeviceTraits } from './utils/deviceInfo';
import {
  captureSilentForegroundLocation,
  defaultLocationAdapter,
  requestAndCaptureForegroundLocation,
} from './utils/location';
import type {
  AlertsResponse,
  BillsResponse,
  ConnectResponse,
  Lang,
  OutstandingResponse,
  OwnerStatusResponse,
  PartyType,
  ReportsResponse,
  StockFilter,
  StockResponse,
  StoredDeviceMeta,
  SummaryResponse,
  TabKey,
} from './types';
import { t } from './i18n/translations';
import { formatRelativeAge } from './utils/format';
import {
  disableDailyAlertNotification,
  enableDailyAlertNotification,
  refreshDailyAlertNotificationIfEnabled,
  registerNotificationTapListener,
} from './utils/notifications';
import {
  clearAuthAndCache,
  getStoredDeviceMeta,
  getStoredLang,
  getStoredNotificationBannerDismissed,
  getStoredNotificationEnabled,
  getStoredNotificationPermissionAsked,
  getStoredToken,
  readEndpointCache,
  setStoredLang,
  setStoredNotificationBannerDismissed,
  setStoredSession,
  updateStoredDeviceMeta,
} from './utils/storage';
import { usePullToRefresh } from './hooks/usePullToRefresh';
import { BottomNav } from './components/BottomNav';
import { LoginScreen } from './screens/LoginScreen';
import { PendingScreen } from './screens/PendingScreen';
import { HomeScreen } from './screens/HomeScreen';
import { AlertsScreen, type AlertFilterKey, getTotalAlertCount } from './screens/AlertsScreen';
import { StockScreen } from './screens/StockScreen';
import { UdhariScreen } from './screens/UdhariScreen';
import { BillsScreen } from './screens/BillsScreen';
import { ReportsScreen } from './screens/ReportsScreen';
import { MoreScreen } from './screens/MoreScreen';

type AuthView = 'login' | 'checking' | 'pending' | 'approved';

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

  const [sessionNotice, setSessionNotice] = useState<string | null>(null);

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
  const [alertFilter, setAlertFilter] = useState<AlertFilterKey>('expired');

  // Notification preference state
  const [notifEnabled, setNotifEnabled] = useState<boolean>(() =>
    getStoredNotificationEnabled()
  );
  const [notifBannerDismissed, setNotifBannerDismissed] = useState<boolean>(() =>
    getStoredNotificationBannerDismissed() || getStoredNotificationPermissionAsked()
  );
  const [notifStatusHint, setNotifStatusHint] = useState<string | null>(null);

  // Endpoint states (pre-hydrated synchronously from local cache for instant open)
  const [summaryState, setSummaryState] = useState<ResourceState<SummaryResponse>>(
    () => cachedResource<SummaryResponse>('summary')
  );
  const [alertsState, setAlertsState] = useState<ResourceState<AlertsResponse>>(
    () => cachedResource<AlertsResponse>('alerts')
  );
  const [reportsState, setReportsState] = useState<ResourceState<ReportsResponse>>(
    () => cachedResource<ReportsResponse>('reports')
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
  const [locationReady, setLocationReady] = useState<boolean>(true);
  const [locationToast, setLocationToast] = useState<string | null>(null);

  const scrollContainerRef = useRef<HTMLElement | null>(null);

  const handleChangeLang = useCallback((nextLang: Lang) => {
    setLang(nextLang);
    setStoredLang(nextLang);
  }, []);

  const resetAllDataState = useCallback(() => {
    setSummaryState(emptyResource());
    setAlertsState(emptyResource());
    setReportsState(emptyResource());
    setStockState(emptyResource());
    setUdhariState(emptyResource());
    setBillsState(emptyResource());
    setActiveTab('home');
  }, []);

  const clearSessionToLogin = useCallback(
    (notice?: string | null) => {
      clearAuthAndCache();
      setToken(null);
      setDeviceMeta(null);
      resetAllDataState();
      setSessionNotice(notice && notice.trim() ? notice.trim() : null);
      setAuthView('login');
    },
    [resetAllDataState]
  );

  const handleApiError = useCallback(
    (err: unknown): boolean => {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
        clearSessionToLogin(formatHttpErrorMessage(err));
        return true;
      }
      return false;
    },
    [clearSessionToLogin]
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
        if (!st.license_valid || resolvedStatus === 'revoked') {
          clearSessionToLogin(st.reason || strings.sessionResetNotice);
          return;
        }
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

        if (resolvedStatus === 'approved') {
          setSessionNotice(null);
          setAuthView('approved');
        } else {
          setAuthView('pending');
        }
      })
      .catch((err) => {
        if (cancelled) return;
        if (err instanceof ApiError && (err.status === 401 || err.status === 403)) {
          clearSessionToLogin(formatHttpErrorMessage(err));
          return;
        }
        // Keep cached Home if already approved; otherwise let PendingScreen display Retry / Cancel
        setAuthView((curr) => (curr === 'checking' ? 'pending' : curr));
      });

    return () => {
      cancelled = true;
    };
  }, [token, clearSessionToLogin, strings.sessionResetNotice]);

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
          error:
            err instanceof ApiError
              ? formatHttpErrorMessage(err)
              : err instanceof Error
                ? err.message
                : strings.connectFailedGeneric,
        };
      });
    }
  }, [token, handleApiError, strings.connectFailedGeneric]);

  const loadAlerts = useCallback(async () => {
    if (!token) return;
    setAlertsState((prev) => (prev.data ? prev : { ...prev, loading: true, error: null }));
    try {
      const res = await getOwnerAlerts(token);
      setAlertsState({
        data: res.data,
        loading: false,
        fromCache: res.fromCache,
        cachedAt: res.cachedAt,
        error: null,
      });
      if (res.data.shop_name) {
        updateStoredDeviceMeta({ shop_name: res.data.shop_name });
      }
      void refreshDailyAlertNotificationIfEnabled({
        alerts: res.data.alerts,
        shopName: res.data.shop_name || deviceMeta?.shop_name,
        lang,
      });
    } catch (err) {
      if (handleApiError(err)) return;
      setAlertsState((prev) => {
        if (prev.data) {
          return {
            ...prev,
            loading: false,
            fromCache: true,
            cachedAt: prev.cachedAt || prev.data.synced_at || new Date().toISOString(),
            error: null,
          };
        }
        return {
          ...prev,
          loading: false,
          error:
            err instanceof ApiError
              ? formatHttpErrorMessage(err)
              : err instanceof Error
                ? err.message
                : strings.connectFailedGeneric,
        };
      });
    }
  }, [token, lang, deviceMeta?.shop_name, handleApiError, strings.connectFailedGeneric]);

  const loadReports = useCallback(async () => {
    if (!token) return;
    setReportsState((prev) => (prev.data ? prev : { ...prev, loading: true, error: null }));
    try {
      const res = await getOwnerReports(token);
      setReportsState({
        data: res.data,
        loading: false,
        fromCache: res.fromCache,
        cachedAt: res.cachedAt,
        error: null,
      });
      if (res.data.shop_name) {
        updateStoredDeviceMeta({ shop_name: res.data.shop_name });
      }
    } catch (err) {
      if (handleApiError(err)) return;
      setReportsState((prev) => {
        if (prev.data) {
          return {
            ...prev,
            loading: false,
            fromCache: true,
            cachedAt: prev.cachedAt || prev.data.synced_at || new Date().toISOString(),
            error: null,
          };
        }
        return {
          ...prev,
          loading: false,
          error:
            err instanceof ApiError
              ? formatHttpErrorMessage(err)
              : err instanceof Error
                ? err.message
                : strings.connectFailedGeneric,
        };
      });
    }
  }, [token, handleApiError, strings.connectFailedGeneric]);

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
            error:
              err instanceof ApiError
                ? formatHttpErrorMessage(err)
                : err instanceof Error
                  ? err.message
                  : strings.connectFailedGeneric,
          };
        });
      }
    } finally {
      if (append) {
        setStockLoadingMore(false);
      }
    }
  }, [token, debouncedStockSearch, stockFilter, handleApiError, strings.connectFailedGeneric]);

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
          error:
            err instanceof ApiError
              ? formatHttpErrorMessage(err)
              : err instanceof Error
                ? err.message
                : strings.connectFailedGeneric,
        };
      });
    }
  }, [token, debouncedUdhariSearch, handleApiError, strings.connectFailedGeneric]);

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
            error:
              err instanceof ApiError
                ? formatHttpErrorMessage(err)
                : err instanceof Error
                  ? err.message
                  : strings.connectFailedGeneric,
          };
        });
      }
    } finally {
      if (append) {
        setBillsLoadingMore(false);
      }
    }
  }, [token, debouncedBillsSearch, billsSaleType, handleApiError, strings.connectFailedGeneric]);

  const loadMoreBills = useCallback(() => {
    if (billsLoadingMore || billsState.loading) return;
    const currentLen = billsState.data?.bills.length || 0;
    const total = billsState.data?.total || 0;
    if (currentLen >= total) return;
    void loadBills(currentLen, true);
  }, [loadBills, billsLoadingMore, billsState.loading, billsState.data]);

  // Fetch when approved or when tab/filters change
  useEffect(() => {
    if (authView !== 'approved' || !token || !locationReady) return;
    if (activeTab === 'home' || activeTab === 'more') {
      void loadSummary();
    }
    if (activeTab === 'home' || activeTab === 'alerts' || activeTab === 'more') {
      void loadAlerts();
    }
    if (activeTab === 'reports') {
      void loadReports();
    }
  }, [authView, token, locationReady, activeTab, loadSummary, loadAlerts, loadReports]);

  const syncLocationOnOpen = useCallback(
    async (allowUpgradePrompt = false) => {
      if (!token) return;
      const now = Date.now();
      if (!allowUpgradePrompt && now - lastLocationSyncRef.current < 5000) {
        return;
      }

      const silent = await captureSilentForegroundLocation(defaultLocationAdapter);
      if (silent.status === 'granted') {
        lastLocationSyncRef.current = now;
        setLocationToast(null);
        setLocationReady(true);
        const traits = await getDeviceTraits();
        void postOwnerLocation(token, {
          fix: silent.fix,
          location_sharing: 'granted',
          source: 'open',
          traits,
        });
        return;
      }

      // Old approved session updating to new APK: trigger native OS popup once before Home data loads
      if (silent.status === 'needs_permission' && allowUpgradePrompt) {
        setLocationReady(false);
        const prompted = await requestAndCaptureForegroundLocation(defaultLocationAdapter);
        setLocationReady(true);
        if (prompted.status === 'granted') {
          lastLocationSyncRef.current = Date.now();
          setLocationToast(null);
          const traits = await getDeviceTraits();
          void postOwnerLocation(token, {
            fix: prompted.fix,
            location_sharing: 'granted',
            source: 'open',
            traits,
          });
        } else {
          setLocationToast(
            prompted.permanentlyDenied
              ? strings.locationSettingsToast
              : strings.locationRequiredToast
          );
          void postOwnerLocation(token, {
            location_sharing: prompted.status === 'denied' ? 'denied' : 'gps_off',
            source: 'open',
          });
        }
      }
    },
    [token, strings.locationRequiredToast, strings.locationSettingsToast]
  );

  useEffect(() => {
    if (authView !== 'approved' || !token) return;
    void syncLocationOnOpen(true);
  }, [authView, token, syncLocationOnOpen]);

  useEffect(() => {
    if (authView !== 'approved' || !token || !locationReady || activeTab !== 'stock') return;
    void loadStock();
  }, [authView, token, locationReady, activeTab, loadStock]);

  useEffect(() => {
    if (authView !== 'approved' || !token || !locationReady || activeTab !== 'udhari') return;
    void loadUdhari();
  }, [authView, token, locationReady, activeTab, loadUdhari]);

  useEffect(() => {
    if (authView !== 'approved' || !token || !locationReady || activeTab !== 'bills') return;
    void loadBills();
  }, [authView, token, locationReady, activeTab, loadBills]);

  const refreshActiveTab = useCallback(
    async (quiet = false) => {
      if (authView !== 'approved' || !token) return;
      if (!quiet) {
        // Explicit pull/button refresh checks status directly too
        try {
          const st = await getOwnerStatus(token);
          if (!st.license_valid || st.status === 'revoked') {
            clearSessionToLogin(st.reason || strings.sessionResetNotice);
            return;
          }
        } catch (err) {
          if (handleApiError(err)) return;
        }
      }

      if (activeTab === 'home') {
        await Promise.all([loadSummary(), loadAlerts()]);
      } else if (activeTab === 'alerts') await loadAlerts();
      else if (activeTab === 'stock') await loadStock();
      else if (activeTab === 'udhari') await loadUdhari();
      else if (activeTab === 'bills') await loadBills();
      else if (activeTab === 'reports') await loadReports();
      else if (activeTab === 'more') await Promise.all([loadSummary(), loadAlerts()]);
    },
    [
      authView,
      token,
      activeTab,
      loadSummary,
      loadAlerts,
      loadReports,
      loadStock,
      loadUdhari,
      loadBills,
      clearSessionToLogin,
      handleApiError,
      strings.sessionResetNotice,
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
    if (!isForeground || authView !== 'approved') return;
    setNowTickMs(Date.now());
    const tickId = window.setInterval(() => {
      setNowTickMs(Date.now());
    }, 1000);
    return () => window.clearInterval(tickId);
  }, [isForeground, authView]);

  // Foreground-only 5s auto-refresh; completely paused when backgrounded/screen off; immediate refresh on foreground/online
  useEffect(() => {
    if (authView !== 'approved' || !token) return;
    const triggerAutoRefresh = (minGapMs: number, checkLocation = false) => {
      if (checkLocation) {
        void syncLocationOnOpen(false);
      }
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
  }, [authView, token, isForeground, syncLocationOnOpen]);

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
    setSessionNotice(null);
    const resolvedStatus =
      resp.status === 'approved' || resp.status === 'revoked' ? resp.status : 'pending';
    if (resolvedStatus === 'revoked') {
      clearSessionToLogin(resp.message || strings.sessionResetNotice);
      return;
    }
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

  // Notification tap opens Alerts tab
  useEffect(() => {
    let cleanup: (() => Promise<void>) | null = null;
    void registerNotificationTapListener(() => {
      setActiveTab('alerts');
      if (scrollContainerRef.current) {
        scrollContainerRef.current.scrollTop = 0;
      }
    }).then((unsub) => {
      cleanup = unsub;
    });
    return () => {
      if (cleanup) {
        void cleanup();
      }
    };
  }, []);

  const handleToggleNotification = useCallback(
    async (next: boolean) => {
      if (!next) {
        await disableDailyAlertNotification();
        setNotifEnabled(false);
        setNotifStatusHint(null);
        return;
      }
      const outcome = await enableDailyAlertNotification({
        alerts: alertsState.data?.alerts,
        shopName:
          summaryState.data?.shop?.name ||
          alertsState.data?.shop_name ||
          deviceMeta?.shop_name,
        lang,
        userInitiated: true,
      });
      setNotifBannerDismissed(true);
      setStoredNotificationBannerDismissed(true);
      if (outcome.status === 'scheduled') {
        setNotifEnabled(true);
        setNotifStatusHint(null);
      } else if (outcome.status === 'unsupported') {
        setNotifEnabled(true);
        setNotifStatusHint(strings.notifWebHint);
      } else {
        setNotifEnabled(false);
        setNotifStatusHint(strings.notifDeniedHint);
      }
    },
    [
      alertsState.data,
      summaryState.data?.shop?.name,
      deviceMeta?.shop_name,
      lang,
      strings.notifWebHint,
      strings.notifDeniedHint,
    ]
  );

  const handleDismissNotifBanner = useCallback(() => {
    setNotifBannerDismissed(true);
    setStoredNotificationBannerDismissed(true);
  }, []);

  const handleLogout = async () => {
    const currentToken = token;
    await disableDailyAlertNotification();
    setNotifEnabled(false);
    if (currentToken) {
      await logoutOwnerPhone(currentToken);
    }
    setLocationReady(true);
    setLocationToast(null);
    clearSessionToLogin(null);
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
        sessionNotice={sessionNotice}
        onDismissNotice={() => setSessionNotice(null)}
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
        onRevoked={(reason) => clearSessionToLogin(reason || strings.sessionResetNotice)}
        onCancel={() => void handleLogout()}
      />
    );
  }

  const shopProfile = summaryState.data?.shop;
  const shopTitle =
    shopProfile?.name || deviceMeta?.shop_name || strings.appName;
  const latestSyncIso =
    summaryState.data?.last_synced_at ||
    alertsState.data?.synced_at ||
    reportsState.data?.synced_at ||
    stockState.data?.last_synced_at ||
    udhariState.data?.last_synced_at ||
    billsState.data?.last_synced_at ||
    null;

  const alertBadgeCount = getTotalAlertCount(alertsState.data?.alerts);

  const syncAge = formatRelativeAge(latestSyncIso, lang, nowTickMs);
  const currentTabTitle: Record<TabKey, string> = {
    home: shopTitle,
    alerts: `${shopTitle} · ${strings.navAlerts}`,
    stock: `${shopTitle} · ${strings.navStock}`,
    udhari: `${shopTitle} · ${strings.navUdhari}`,
    bills: `${shopTitle} · ${strings.navBills}`,
    reports: `${shopTitle} · ${strings.navReports}`,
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

        {locationToast && (
          <div className="banner warn" role="status" style={{ marginBottom: 10 }}>
            <span>{locationToast}</span>
          </div>
        )}

        {activeTab === 'home' && (
          <HomeScreen
            lang={lang}
            data={summaryState.data}
            alerts={alertsState.data?.alerts}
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
            onOpenAlerts={(f) => {
              if (f) setAlertFilter(f);
              handleTabSelect('alerts');
            }}
            onOpenUdhari={(type) => {
              setUdhariType(type);
              handleTabSelect('udhari');
            }}
            onNavigateTab={handleTabSelect}
          />
        )}

        {activeTab === 'alerts' && token && (
          <AlertsScreen
            lang={lang}
            token={token}
            shopName={shopProfile?.name || deviceMeta?.shop_name || ''}
            initialFilter={alertFilter}
            data={alertsState.data}
            loading={alertsState.loading}
            fromCache={alertsState.fromCache}
            cachedAt={alertsState.cachedAt}
            error={alertsState.error}
            nowMs={nowTickMs}
            showNotifBanner={!notifEnabled && !notifBannerDismissed}
            onEnableNotif={() => void handleToggleNotification(true)}
            onDismissNotifBanner={handleDismissNotifBanner}
            onRefresh={() => void triggerRefresh()}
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
            shopName={shopProfile?.name || deviceMeta?.shop_name || ''}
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

        {activeTab === 'reports' && token && (
          <ReportsScreen
            lang={lang}
            token={token}
            shop={shopProfile}
            data={reportsState.data}
            loading={reportsState.loading}
            fromCache={reportsState.fromCache}
            cachedAt={reportsState.cachedAt}
            error={reportsState.error}
            nowMs={nowTickMs}
            onRefresh={() => void triggerRefresh()}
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
            notifEnabled={notifEnabled}
            notifStatusHint={notifStatusHint}
            onToggleNotif={handleToggleNotification}
            onNavigateTab={handleTabSelect}
            onLogout={handleLogout}
          />
        )}
      </main>

      <BottomNav
        activeTab={activeTab}
        onSelect={handleTabSelect}
        lang={lang}
        alertBadgeCount={alertBadgeCount}
      />
    </div>
  );
}

export default App;
