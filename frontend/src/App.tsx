import { QuickSearch } from "./components/QuickSearch";
import { lazy, Suspense, useCallback, useEffect, useRef, useState, useLayoutEffect, useSyncExternalStore } from "react";
import {
  Activity,
  Ban,
  Calculator,
  Wallet,
  ChevronDown,
  SlidersHorizontal,
  Tags,
  Database,
  Globe,
  Lock,
  Monitor,
  Moon,
  RefreshCw,
  Settings,
  ShieldAlert,
  Star,
  Sun,
  Trash2,
  TrendingUp,
  UserSearch,
} from "lucide-react";
import { ApiError, api, formatShortDate, generateOperationId, isAbortError } from "./api";
import { LoadingRows, BackToTop } from "./components/PageFeedback";
import { OverviewTab } from "./components/OverviewTab";
import { TabErrorBoundary } from "./components/TabErrorBoundary";
import { applyTheme, readStoredTheme, resolveTheme, subscribeSystemTheme, type ThemePreference } from "./theme";
import type {
  AdminOpState,
  CalculatorPrefill,
  DataMode,
  OverviewResponse,
  ServicesStatusResponse,
  TabId,
  TrendDays,
  PriceMetric,
} from "./types";
import {
  FRONTEND_TAB_ORDER,
  type FrontendTabId,
  isPolicyRejectionErrorCode,
  resolveActiveTabRenderMode,
  resolveAlertsReadCapability,
  resolveDigestCardVisible,
  resolveTabAccessState,
  resolveTabVisibleInNav,
  resolveWatchlistCapability,
  shouldAcceptServicesStatusSnapshot,
} from "./utils/serviceAccess";

const DealsTab = lazy(() => import("./components/DealsTab"));
const TrendTab = lazy(() =>
  import("./components/TrendTab").then((m) => ({ default: m.TrendTab }))
);
const TradersTab = lazy(() =>
  import("./components/TradersTab").then((m) => ({ default: m.TradersTab }))
);
const UserTimelineTab = lazy(() =>
  import("./components/UserTimelineTab").then((m) => ({ default: m.UserTimelineTab }))
);
const WatchlistTab = lazy(() =>
  import("./components/WatchlistTab").then((m) => ({ default: m.WatchlistTab }))
);
const AssetsTab = lazy(() => import("./components/AssetsTab"));
const CalculatorTab = lazy(() =>
  import("./components/CalculatorTab").then((m) => ({ default: m.CalculatorTab }))
);
const AdminTab = lazy(() =>
  import("./components/AdminTab").then((m) => ({ default: m.AdminTab }))
);

const VALID_TABS = new Set<TabId>([
  "overview",
  "trends",
  "deals",
  "traders",
  "timeline",
  "watchlist",
  "assets",
  "calculator",
  "admin",
]);

const TAB_LABELS: Record<TabId, string> = {
  overview: "总览预警",
  trends: "价格趋势",
  deals: "捡漏中心",
  traders: "倒手雷达榜",
  timeline: "查人时间线",
  watchlist: "我的关注",
  assets: "我的资产",
  calculator: "残值计算器",
  admin: "管理后台",
};
const MANAGED_QUERY_KEYS = [
  "tab",
  "vendor",
  "sku",
  "days",
  "user",
  "calc_sku",
  "compare",
  "market_source",
  "market_metric",
] as const;

interface UrlRouteState {
  tab: TabId;
  metric: PriceMetric;
  source: DataMode;
  vendor: string;
  sku: string | null;
  days: TrendDays;
  compare: string[];
  user: string;
  calcSku: string | null;
}

function parseTrendDays(raw: string | null): TrendDays {
  const cleaned = (raw || "").trim();
  if (cleaned === "7") return 7;
  if (cleaned === "30") return 30;
  if (cleaned === "90") return 90;
  if (cleaned === "0") return 0;
  return 90;
}

function parseCompareSkus(raw: string | null): string[] {
  if (!raw) return [];
  const seen = new Set<string>();
  const list: string[] = [];
  for (const part of raw.split(",")) {
    const cleaned = part.trim();
    if (!cleaned || seen.has(cleaned)) continue;
    seen.add(cleaned);
    list.push(cleaned);
    if (list.length >= 4) break;
  }
  return list.length >= 2 ? list : [];
}

function parseUrlState(search: string): UrlRouteState {
  const params = new URLSearchParams(search);
  const rawTab = (params.get("tab") || "").trim();
  const tab: TabId = VALID_TABS.has(rawTab as TabId) ? (rawTab as TabId) : "overview";
  const source = params.get("market_source");
  const rawVendor = (params.get("vendor") || "").trim();
  const rawSku = (params.get("sku") || "").trim();
  const rawUser = (params.get("user") || "").trim();
  const rawCalcSku = (params.get("calc_sku") || "").trim();
  return {
    tab,
    source: ["deals","calculator","trends"].includes(tab) && (source === "real" || source === "demo") ? source : "all",
    metric: tab === "trends" && params.get("market_metric") === "ask_price" ? "ask_price" : "net_premium",
    vendor: tab === "trends" && rawVendor ? rawVendor : "ALL",
    sku: tab === "trends" && rawSku ? rawSku : null,
    days: tab === "trends" ? parseTrendDays(params.get("days")) : 90,
    compare: tab === "trends" ? parseCompareSkus(params.get("compare")) : [],
    user: tab === "timeline" && rawUser ? rawUser : "",
    calcSku: tab === "calculator" && rawCalcSku ? rawCalcSku : null,
  };
}

function buildUrlForState(state: UrlRouteState): string {
  // 仅修改本应用管理的 query 键，保留外部链接附带的其他无关参数与 hash
  const params = new URLSearchParams(window.location.search);
  for (const key of MANAGED_QUERY_KEYS) {
    params.delete(key);
  }
  if (state.tab !== "overview") {
    params.set("tab", state.tab);
  }
  if (["trends","calculator","deals"].includes(state.tab) && state.source !== "all")
    params.set("market_source", state.source);
  if (state.tab === "trends") {
    if (state.metric !== "net_premium") params.set("market_metric", state.metric);
    if (state.vendor && state.vendor !== "ALL") {
      params.set("vendor", state.vendor);
    }
    if (state.sku) {
      params.set("sku", state.sku);
    }
    if (state.days !== 90) {
      params.set("days", String(state.days));
    }
    if (state.compare.length >= 2) {
      params.set("compare", state.compare.slice(0, 4).join(","));
    }
  }
  if (state.tab === "timeline" && state.user) {
    params.set("user", state.user);
  }
  if (state.tab === "calculator" && state.calcSku) {
    params.set("calc_sku", state.calcSku);
  }
  const qs = params.toString();
  const pathname = window.location.pathname || "/";
  const hash = window.location.hash || "";
  return qs ? `${pathname}?${qs}${hash}` : `${pathname}${hash}`;
}

function syncBrowserUrl(state: UrlRouteState, historyMode: "push" | "replace"): void {
  try {
    const nextUrl = buildUrlForState(state);
    const currentUrl = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (nextUrl === currentUrl) return;
    if (historyMode === "push") {
      window.history.pushState(null, "", nextUrl);
    } else {
      window.history.replaceState(window.history.state, "", nextUrl);
    }
  } catch {
    // 忽略受限环境下的 History API 异常
  }
}

// 原帖参数只跟随当前历史条目，不把卖家信息或用户输入拼进分享链接。
function calculatorSource(sku: string | null): CalculatorPrefill | null {
  const saved = window.history.state?.offer;
  return !sku ? null : saved?.sku_key === sku ? saved : { sku_key: sku };
}

export default function App() {
  const initialRouteRef = useRef<UrlRouteState | null>(null);
  if (initialRouteRef.current === null) {
    initialRouteRef.current = parseUrlState(window.location.search);
  }

  const [toolsOpen, setToolsOpen] = useState(false);
  const [navOpen, setNavOpen] = useState(false);
  const tabStrip = useRef<HTMLDivElement>(null);
  const [trendMetric, setTrendMetric] = useState(initialRouteRef.current.metric);
  const [mode, setMode] = useState<DataMode>(initialRouteRef.current.source);
  const [preference, setPreference] = useState<ThemePreference>(readStoredTheme);
  // DOM 与图表使用同一份实际配色，固定主题不随系统变化。
  const theme = useSyncExternalStore(subscribeSystemTheme, () => resolveTheme(preference), () => resolveTheme(preference));
  const [activeTab, setActiveTab] = useState<TabId>(initialRouteRef.current.tab);
  const [snapshot, setSnapshot] = useState<{ mode: DataMode; data: OverviewResponse } | null>(null);
  const [overviewLoading, setOverviewLoading] = useState(false);
  const [overviewError, setOverviewError] = useState<string | null>(null);
  const [servicesStatus, setServicesStatus] = useState<ServicesStatusResponse | null>(null);
  const [servicesLoaded, setServicesLoaded] = useState(false);
  const [servicesRefreshTick, setServicesRefreshTick] = useState(0);
  const [servicesSyncWarning, setServicesSyncWarning] = useState<string | null>(null);
  const minServiceRevisionRef = useRef(0);
  const pendingDataRefreshAfterPolicyRef = useRef(false);
  const [refreshKey, setRefreshKey] = useState(0);
  const [prefsVersion, setPrefsVersion] = useState(0);

  useLayoutEffect(() => {
    applyTheme(preference);
  }, [preference, theme]);

  const [trendVendor, setTrendVendor] = useState<string>(initialRouteRef.current.vendor);
  const [trendSku, setTrendSku] = useState<string | null>(initialRouteRef.current.sku);
  const [trendDays, setTrendDays] = useState<TrendDays>(initialRouteRef.current.days);
  const [trendCompareSkus, setTrendCompareSkus] = useState<string[]>(initialRouteRef.current.compare);
  const [selectedUser, setSelectedUser] = useState<string>(initialRouteRef.current.user);
  const [calcPrefill, setCalcPrefill] = useState<CalculatorPrefill | null>(
    calculatorSource(initialRouteRef.current.calcSku)
  );

  const [syncing, setSyncing] = useState(false);
  const [syncPending, setSyncPending] = useState(false);
  const [syncPendingOpId, setSyncPendingOpId] = useState<string | null>(null);
  const [syncTrackUnmatched, setSyncTrackUnmatched] = useState(false);
  const [syncPendingNotice, setSyncPendingNotice] = useState<string | null>(null);
  const [syncChecking, setSyncChecking] = useState(false);
  const [demoBusy, setDemoBusy] = useState(false);
  const [toast, setToast] = useState<{ text: string; isError?: boolean } | null>(null);

  const syncPendingOpIdRef = useRef<string | null>(syncPendingOpId);
  syncPendingOpIdRef.current = syncPendingOpId;

  const overviewLoadedRef = useRef(false);


  const activeTabRef = useRef(activeTab);
  activeTabRef.current = activeTab;

  const trendVendorRef = useRef(trendVendor);
  trendVendorRef.current = trendVendor;

  const trendSkuRef = useRef(trendSku);
  trendSkuRef.current = trendSku;

  const trendDaysRef = useRef(trendDays);
  trendDaysRef.current = trendDays;

  const trendCompareRef = useRef(trendCompareSkus);
  trendCompareRef.current = trendCompareSkus;

  const selectedUserRef = useRef(selectedUser);
  selectedUserRef.current = selectedUser;

  const calcSkuRef = useRef<string | null>(calcPrefill?.sku_key ?? null);
  calcSkuRef.current = calcPrefill?.sku_key ?? null;

  const isTabVisibleInNav = useCallback(
    (tab: FrontendTabId): boolean => resolveTabVisibleInNav(tab, servicesStatus),
    [servicesStatus]
  );

  const overviewAccessState = resolveTabAccessState("overview", servicesStatus);
  const firstAvailableTab: FrontendTabId | null =
    FRONTEND_TAB_ORDER.find((t) => resolveTabAccessState(t, servicesStatus) === "ok") ?? null;

  const activeRenderMode = resolveActiveTabRenderMode({
    activeTab,
    servicesLoaded,
    servicesStatus,
  });

  // 壳层以受保护核心探针 GET /api/services/status 就绪为准，绝不因总览接口临时 503 卡死其他可用 Tab
  const isBootReady = servicesLoaded || snapshot !== null || activeTab === "admin";
  const publicMode = Boolean(servicesStatus?.public_mode ?? snapshot?.data.public_mode);
  const effectiveMode: DataMode = publicMode ? "real" : mode;
  // 切换真实/演示行情时，不能把上一模式的榜单短暂展示在新筛选下。
  const overview = snapshot?.mode === effectiveMode ? snapshot.data : null;
  overviewLoadedRef.current = overview !== null;
  const watchlistCap = resolveWatchlistCapability(publicMode, servicesStatus);
  const alertsReadCap = resolveAlertsReadCapability(publicMode, servicesStatus);
  const digestCardVisible = resolveDigestCardVisible(servicesStatus);

  const notify = useCallback((text: string, isError = false) => {
    setToast({ text, isError });
  }, []);

  useEffect(() => {
    if (!toast) return;
    const t = window.setTimeout(() => setToast(null), 5000);
    return () => window.clearTimeout(t);
  }, [toast]);

  // 首次加载时规范化非法或默认总览的查询参数，并监听浏览器前进/后退原子恢复状态
  useEffect(() => {
    const initial = initialRouteRef.current!;
    syncBrowserUrl(initial, "replace");

    const onPopState = () => {
      const parsed = parseUrlState(window.location.search);
      setActiveTab(parsed.tab);
      setTrendVendor(parsed.vendor);
      setTrendSku(parsed.sku);
      setTrendDays(parsed.days);
      if (["deals","calculator","trends"].includes(parsed.tab)) setMode(parsed.source);
      if (parsed.tab === "trends") {
        setTrendMetric(parsed.metric);
      }
      setTrendCompareSkus(parsed.compare);
      setSelectedUser(parsed.user);
      setCalcPrefill(calculatorSource(parsed.calcSku));
    };

    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  // 加载前台服务可用状态（受防锁死保护；支持 min_revision 强制跨 Worker 直读与短重试防旧快照回退）
  useEffect(() => {
    const controller = new AbortController();
    let retryTimer: number | null = null;
    let attempts = 0;
    const MAX_STALE_RETRIES = 2;

    const fetchStatus = () => {
      const requiredRev = minServiceRevisionRef.current;
      api
        .getServicesStatus({
          minRevision: requiredRev > 0 ? requiredRev : undefined,
          signal: controller.signal,
        })
        .then((status) => {
          if (controller.signal.aborted) return;
          if (!shouldAcceptServicesStatusSnapshot(status.revision, minServiceRevisionRef.current)) {
            if (attempts < MAX_STALE_RETRIES) {
              attempts += 1;
              retryTimer = window.setTimeout(fetchStatus, 250);
              return;
            }
            setServicesSyncWarning(
              "访问设置尚未更新，请重试。"
            );
            setServicesLoaded(true);
            return;
          }
          if (status.revision > minServiceRevisionRef.current) {
            minServiceRevisionRef.current = status.revision;
          }
          setServicesSyncWarning(null);
          setServicesStatus(status);
          setServicesLoaded(true);
          if (pendingDataRefreshAfterPolicyRef.current) {
            pendingDataRefreshAfterPolicyRef.current = false;
            setRefreshKey((k) => k + 1);
          }
        })
        .catch((err) => {
          if (isAbortError(err)) return;
          if (
            err instanceof ApiError &&
            err.errorCode === "service_policy_revision_pending" &&
            attempts < MAX_STALE_RETRIES
          ) {
            attempts += 1;
            retryTimer = window.setTimeout(fetchStatus, 250);
            return;
          }
          if (minServiceRevisionRef.current > 0) {
            setServicesSyncWarning(
              "访问设置尚未更新，请重试。"
            );
          }
          setServicesLoaded(true);
        });
    };

    fetchStatus();
    return () => {
      controller.abort();
      if (retryTimer !== null) {
        window.clearTimeout(retryTimer);
      }
    };
  }, [servicesRefreshTick, refreshKey]);

  // 独立加载总览数据：仅驱动总览页与顶栏统计，不阻塞 ?tab=trends / ?tab=traders / ?tab=admin 等其他页面
  useEffect(() => {
    if (!servicesLoaded) return;
    if (overviewAccessState !== "ok") {
      setOverviewLoading(false);
      setOverviewError(null);
      return;
    }
    const controller = new AbortController();
    setOverviewLoading(true);
    if (!overviewLoadedRef.current) {
      setOverviewError(null);
    }

    api
      .getOverview(effectiveMode, controller.signal)
      .then((data) => {
        if (controller.signal.aborted) return;
        setSnapshot({ mode: effectiveMode, data });
        setOverviewError(null);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        if (
          err instanceof ApiError &&
          (isPolicyRejectionErrorCode(err.errorCode) || err.status === 401)
        ) {
          // 明确命中策略停用或鉴权变更时刷新服务状态，转由受限状态卡片接管
          setServicesRefreshTick((k) => k + 1);
          setOverviewError(null);
          return;
        }
        const msg = err instanceof Error ? err.message : "加载总览失败";
        if (!overviewLoadedRef.current) {
          setOverviewError(msg);
        } else if (activeTabRef.current === "overview") {
          notify(msg, true);
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setOverviewLoading(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [effectiveMode, refreshKey, servicesLoaded, overviewAccessState, notify]);

  const refreshServicesStatus = useCallback(() => {
    setServicesRefreshTick((k) => k + 1);
  }, []);

  const bumpAll = useCallback(() => {
    setRefreshKey((k) => k + 1);
  }, []);

  const handleServicePolicyChanged = useCallback((nextRevision?: number) => {
    if (
      typeof nextRevision === "number" &&
      Number.isFinite(nextRevision) &&
      nextRevision > minServiceRevisionRef.current
    ) {
      minServiceRevisionRef.current = nextRevision;
    }
    pendingDataRefreshAfterPolicyRef.current = true;
    setServicesRefreshTick((k) => k + 1);
  }, []);

  const handleAuthChanged = useCallback(() => {
    pendingDataRefreshAfterPolicyRef.current = true;
    setServicesRefreshTick((k) => k + 1);
  }, []);

  const handlePrefsChanged = useCallback(() => {
    setPrefsVersion((v) => v + 1);
    setRefreshKey((k) => k + 1);
  }, []);

  const applyServerSyncState = useCallback((op: AdminOpState) => {
    // 若本地正按特定 op_id 追踪某次超时提交，不以通用轮询状态盲目覆盖或解锁
    if (syncPendingOpIdRef.current) return;
    if (op.running) {
      setSyncPending(true);
      setSyncTrackUnmatched(false);
      setSyncPendingNotice(
        "行情正在更新，请勿重复提交。可点击「刷新状态」查看进度。"
      );
    } else {
      setSyncPending(false);
      setSyncTrackUnmatched(false);
      setSyncPendingNotice(null);
    }
  }, []);

  const handleClearSyncPending = useCallback(() => {
    setSyncPending(false);
    setSyncPendingOpId(null);
    setSyncTrackUnmatched(false);
    setSyncPendingNotice(null);
    bumpAll();
  }, [bumpAll]);

  const handleSyncRss = useCallback(
    async (onError?: (err: unknown, fallback: string) => void) => {
      if (syncing || syncPending) return;
      const opId = generateOperationId("sync");
      setSyncing(true);
      try {
        const res = await api.syncRss({ opId });
        setSyncPending(false);
        setSyncPendingOpId(null);
        setSyncTrackUnmatched(false);
        setSyncPendingNotice(null);
        if (res.lease_lost) {
          notify("本次更新已过期，结果未保存。请稍后重试。", true);
        } else if (res.status === "ok") {
          notify(`行情已更新：共获取 ${res.fetched} 帖，新增 ${res.added} 帖，识别出交易 ${res.parsed_trades} 条。`);
        } else {
          notify(`行情更新失败：${res.error || "请稍后重试"}`, true);
        }
        bumpAll();
      } catch (err) {
        if (err instanceof ApiError && (err.isTimeout || err.status === 409)) {
          setSyncPending(true);
          setSyncTrackUnmatched(false);
          if (err.isTimeout) {
            setSyncPendingOpId(opId);
          } else {
            setSyncPendingOpId(null);
          }
          const notice =
            err.status === 409
              ? "行情正在更新，请勿重复提交。可点击「刷新状态」查看进度。"
              : "等待超时，行情可能仍在更新。请先点击「刷新状态」，不要重复提交。";
          setSyncPendingNotice(notice);
          notify(
            err.status === 409
              ? "行情正在更新，请勿重复提交"
              : "尚未确认更新结果，请勿重复提交"
          );
          return;
        }
        if (onError) {
          onError(err, "行情更新异常");
        } else if (err instanceof ApiError && err.status === 401) {
          notify(err.message || "该操作需要管理员权限，请先前往「管理后台」登录", true);
        } else {
          notify(err instanceof Error ? err.message : "行情更新异常", true);
        }
      } finally {
        setSyncing(false);
      }
    },
    [syncing, syncPending, notify, bumpAll]
  );

  const handleCheckSyncStatus = useCallback(
    async (onError?: (err: unknown, fallback: string) => void) => {
      if (syncChecking) return;
      setSyncChecking(true);
      try {
        const targetOpId = syncPendingOpIdRef.current;
        const ops = await api.getAdminOpsStatus({ syncOpId: targetOpId });
        const op = ops.sync;

        if (targetOpId) {
          const tracked = op.tracked;
          if (tracked && tracked.found) {
            if (tracked.running) {
              setSyncPending(true);
              setSyncTrackUnmatched(false);
              setSyncPendingNotice(
                "行情正在更新，请勿重复提交。可点击「刷新状态」查看进度。"
              );
              notify("本次行情仍在更新，请稍后刷新");
            } else {
              setSyncPending(false);
              setSyncPendingOpId(null);
              setSyncTrackUnmatched(false);
              setSyncPendingNotice(null);
              if (tracked.status === "ok") {
                notify(tracked.message || "本次行情更新已完成");
              } else {
                notify(tracked.message || "本次行情更新失败", true);
              }
              bumpAll();
            }
          } else {
            // 未查到该次 op_id 记录：绝不把其他后续轮次结果冒充为本次结果
            setSyncPending(true);
            setSyncTrackUnmatched(true);
            const unmatchedMsg =
              "未找到更新结果，请先核对上次更新时间再决定是否重试。";
            setSyncPendingNotice(unmatchedMsg);
            notify(unmatchedMsg, true);
            bumpAll();
          }
          return;
        }

        if (op.running) {
          setSyncPending(true);
          setSyncTrackUnmatched(false);
          setSyncPendingNotice(
            "行情正在更新，请勿重复提交。可点击「刷新状态」查看进度。"
          );
          notify("行情仍在更新，请稍后刷新");
        } else {
          setSyncPending(false);
          setSyncTrackUnmatched(false);
          setSyncPendingNotice(null);
          if (op.status === "ok") {
            notify(op.message || "行情更新已完成");
          } else if (op.status === "error") {
            notify(op.message || "最近一次行情更新失败", true);
          } else {
            notify("当前没有正在进行的更新");
          }
          bumpAll();
        }
      } catch (err) {
        if (onError) {
          onError(err, "无法获取更新进度");
        } else {
          notify(err instanceof Error ? err.message : "无法获取更新进度", true);
        }
      } finally {
        setSyncChecking(false);
      }
    },
    [syncChecking, notify, bumpAll]
  );

  const handleLoadDemo = async () => {
    setDemoBusy(true);
    try {
      const res = await api.loadDemo();
      notify(`已导入演示数据：${res.fetched} 帖 / ${res.parsed_trades} 条交易 / ${res.flip_pairs} 组低收高出记录。`);
      bumpAll();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        notify(err.message || "该操作需要管理员权限，请先前往「管理后台」登录", true);
      } else {
        notify(err instanceof Error ? err.message : "导入演示数据失败", true);
      }
    } finally {
      setDemoBusy(false);
    }
  };

  const handleClearDemo = async () => {
    if (!window.confirm("清空全部演示帖子及其行情记录？此操作无法撤销，真实数据不受影响。")) return;
    setDemoBusy(true);
    try {
      const res = await api.clearDemo();
      notify(`已清空演示数据（移除 ${res.deleted_posts} 帖），真实行情未受影响。`);
      bumpAll();
    } catch (err) {
      if (err instanceof ApiError && err.status === 401) {
        notify(err.message || "该操作需要管理员权限，请先前往「管理后台」登录", true);
      } else {
        notify(err instanceof Error ? err.message : "清空演示数据失败", true);
      }
    } finally {
      setDemoBusy(false);
    }
  };

  // 异步加载完成时仍使用当前筛选，避免机型自动补齐覆盖分享参数。
  const marketRef = useRef({ source: effectiveMode, metric: trendMetric });
  marketRef.current = { source: effectiveMode, metric: trendMetric };
  const buildCurrentRoute = useCallback(
    (overrides: Partial<UrlRouteState>): UrlRouteState => ({
      ...marketRef.current,
      tab: activeTabRef.current,
      vendor: trendVendorRef.current,
      sku: trendSkuRef.current,
      days: trendDaysRef.current,
      compare: trendCompareRef.current,
      user: selectedUserRef.current,
      calcSku: calcSkuRef.current,
      ...overrides,
    }),
    []
  );

  function updateMarket(source: DataMode, metric: PriceMetric) {
    setMode(source);
    setTrendMetric(metric);
    if (["deals","calculator","trends"].includes(activeTab) && (source !== effectiveMode || metric !== trendMetric)) {
      syncBrowserUrl(buildCurrentRoute({source, metric}), "push");
    }
  }

  const handleSelectTab = useCallback(
    (tab: TabId) => {
      setActiveTab(tab);
      syncBrowserUrl(buildCurrentRoute({ tab }), "push");
    },
    [buildCurrentRoute]
  );

  function returnHome() {
    // 在首页再次点击也要收起菜单并回到顶部，不重复写入历史。
    setNavOpen(false);
    setToolsOpen(false);
    const home = overviewAccessState === "ok" ? "overview" : firstAvailableTab ?? "overview";
    if (activeTab !== home) handleSelectTab(home);
    window.scrollTo(0, 0);
  }

  const navigateToSku = useCallback(
    (vendor: string, skuKey?: string, days: TrendDays = trendDaysRef.current) => {
      const nextVendor = vendor || "ALL";
      const nextSku = skuKey ?? null;
      // 首页周榜指定七天，其他入口沿用上次查看的周期。
      setTrendDays(days);
      trendDaysRef.current = days;
      setTrendVendor(nextVendor);
      setTrendSku(nextSku);
      setTrendCompareSkus([]);
      trendCompareRef.current = [];
      setActiveTab("trends");
      syncBrowserUrl(
        buildCurrentRoute({ tab: "trends", vendor: nextVendor, sku: nextSku, days, compare: [] }),
        "push"
      );
    },
    [buildCurrentRoute]
  );

  const navigateToCompareSkus = useCallback(
    (skuKeys: string[]) => {
      const cleaned = skuKeys.filter(Boolean).slice(0, 4);
      if (cleaned.length < 2) {
        if (cleaned.length === 1) {
          navigateToSku("ALL", cleaned[0]);
        }
        return;
      }
      // 跨商家对比不复用上次单机的商家与机型，退出时回到首个勾选项。
      setTrendVendor("ALL");
      setTrendSku(cleaned[0]);
      setTrendCompareSkus(cleaned);
      trendCompareRef.current = cleaned;
      setActiveTab("trends");
      syncBrowserUrl(buildCurrentRoute({ tab: "trends", vendor: "ALL", sku: cleaned[0], compare: cleaned }), "push");
    },
    [buildCurrentRoute, navigateToSku]
  );

  const handleTrendRouteChange = useCallback(
    (
      next: { vendor: string; sku: string | null; days?: TrendDays; compare?: string[] },
      historyMode: "push" | "replace" = "push"
    ) => {
      const nextVendor = next.vendor || "ALL";
      const nextDays = next.days !== undefined ? next.days : trendDaysRef.current;
      const nextCompare = next.compare !== undefined ? next.compare : trendCompareRef.current;
      setTrendVendor(nextVendor);
      setTrendSku(next.sku);
      if (next.days !== undefined) {
        setTrendDays(next.days);
        trendDaysRef.current = next.days;
      }
      if (next.compare !== undefined) {
        setTrendCompareSkus(next.compare);
        trendCompareRef.current = next.compare;
      }
      if (activeTabRef.current === "trends") {
        syncBrowserUrl(
          buildCurrentRoute({
            tab: "trends",
            vendor: nextVendor,
            sku: next.sku,
            days: nextDays,
            compare: nextCompare,
          }),
          historyMode
        );
      }
    },
    [buildCurrentRoute]
  );

  const handleOpenCalculator = useCallback(
    (prefill: CalculatorPrefill) => {
      setCalcPrefill({ ...prefill });
      const nextSku = prefill.sku_key ?? null;
      calcSkuRef.current = nextSku;
      setActiveTab("calculator");
      syncBrowserUrl(buildCurrentRoute({ tab: "calculator", calcSku: nextSku }), "push");
      try { history.replaceState({ ...history.state, offer: prefill }, ""); }
      catch { /* 浏览器限制历史状态时仍可正常使用本次估价。 */ }
    },
    [buildCurrentRoute]
  );

  const navigateToUser = useCallback(
    (creator: string) => {
      const cleaned = creator.trim();
      setSelectedUser(cleaned);
      setActiveTab("timeline");
      syncBrowserUrl(buildCurrentRoute({ tab: "timeline", user: cleaned }), "push");
    },
    [buildCurrentRoute]
  );

  const handleSelectUser = useCallback(
    (creator: string, historyMode: "push" | "replace" = "push") => {
      const cleaned = creator.trim();
      setSelectedUser(cleaned);
      if (activeTabRef.current === "timeline") {
        syncBrowserUrl(buildCurrentRoute({ tab: "timeline", user: cleaned }), historyMode);
      }
    },
    [buildCurrentRoute]
  );

  const syncMeta = overview?.sync_meta;
  const hasDemo = (overview?.stats.demo_posts ?? 0) > 0;
  const unreadCount = overview?.stats.unread_alerts ?? 0;
  // 从商家、预警或浏览器历史跳转时也要收起菜单，避免新页面被遮挡。
  useLayoutEffect(() => {
    setNavOpen(false);
    setToolsOpen(false);
    if (window.matchMedia?.("(max-width: 640px)").matches) window.scrollTo(0, 0);
  }, [activeTab]);

  // 未读角标异步出现、屏幕旋转都会改变标签位置，只滚动导航本身。
  useLayoutEffect(() => {
    const strip = tabStrip.current;
    const selected = strip?.querySelector<HTMLElement>(".active");
    if (navOpen || !strip || !selected) return;
    const centerTab = () => {
      if (strip.scrollWidth > strip.clientWidth) {
        strip.scrollLeft = selected.offsetLeft - (strip.clientWidth - selected.offsetWidth) / 2;
      }
    };
    centerTab();
    window.addEventListener("resize", centerTab);
    return () => window.removeEventListener("resize", centerTab);
  }, [activeTab, navOpen, servicesLoaded, unreadCount]);

  return (
    <div className="app-shell">
      {/* 顶部全局栏 */}
      <header className="topbar">
        <div className="topbar-inner">
          <div className="brand">
            <button type="button" className="mobile-brand home-logo" onClick={returnHome} aria-label="VPS 行情雷达，返回首页">
              <img className="brand-icon" src="/favicon.svg" alt="" />
              VPS 行情雷达
            </button>
            <div>
              <div className="brand-title">
                <span className="desktop-title">{TAB_LABELS[activeTab]}</span>
                {isBootReady && publicMode && (
                  <span className="status-pill">
                    <Globe size={11} />
                    公开访问
                  </span>
                )}
              </div>
            </div>
          </div>

          {servicesLoaded && <QuickSearch key={effectiveMode} mode={effectiveMode}
            plans={resolveTabAccessState("trends", servicesStatus) === "ok"}
            people={resolveTabAccessState("traders", servicesStatus) === "ok" && resolveTabAccessState("timeline", servicesStatus) === "ok"}
            openSku={navigateToSku} openUser={navigateToUser} />}
          <button
            type="button"
            className="btn mobile-tools"
            aria-controls="page-tools"
            aria-expanded={toolsOpen}
            onClick={() => setToolsOpen(!toolsOpen)}
          >
            <SlidersHorizontal size={16} />
            {syncPending ? "更新待确认" : syncing ? "更新中" : publicMode ? "工具" :
              mode === "real" ? "仅真实" : mode === "demo" ? "仅演示" : "全部数据"}
          </button>
          <div id="page-tools" className={`topbar-controls${toolsOpen ? " is-open" : ""}`}>
            <div className="segmented theme-picker" role="group" aria-label="外观主题">
              {([
                ["light", "浅色", Sun],
                ["dark", "深色", Moon],
                ["system", "跟随系统", Monitor],
              ] as const).map(([value, label, Icon]) => (
                <button
                  key={value}
                  type="button"
                  title={label}
                  aria-label={label}
                  aria-pressed={preference === value}
                  onClick={() => setPreference(value)}
                >
                  <Icon size={16} />
                </button>
              ))}
            </div>

            {!isBootReady ? (
              <span className="status-pill mono">
                <span className="status-dot" />
                连接中…
              </span>
            ) : (
              <>
                {/* 公开模式下隐藏演示开关与数据隔离切换 */}
                {!publicMode && (
                  <div className="segmented" title="选择数据范围">
                    <button className={mode === "all" ? "active" : ""} onClick={() => updateMarket("all", trendMetric)}>
                      全部
                    </button>
                    <button className={mode === "real" ? "active" : ""} onClick={() => updateMarket("real", trendMetric)}>
                      仅真实
                    </button>
                    <button className={mode === "demo" ? "active" : ""} onClick={() => updateMarket("demo", trendMetric)}>
                      仅演示
                    </button>
                  </div>
                )}

                {/* RSS 状态 */}
                <span className="status-pill mono" title={syncMeta?.error_message || "行情更新状态"}>
                  <span
                    className={`status-dot ${
                      syncMeta?.status === "ok" ? "ok" : syncMeta?.status === "error" ? "error" : ""
                    }`}
                  />
                  {syncMeta?.last_sync_at ? `上次更新 ${formatShortDate(syncMeta.last_sync_at)}` : "尚未更新"}
                </span>

                {publicMode ? (
                  <button className="btn" onClick={bumpAll} title="刷新当前页面数据">
                    <RefreshCw size={13} />
                    刷新行情
                  </button>
                ) : (
                  <>
                    <button
                      className="btn btn-primary"
                      onClick={() => void handleSyncRss()}
                      disabled={syncing || syncPending}
                      title={syncPendingNotice || undefined}
                    >
                      <RefreshCw size={13} className={syncing ? "spin" : ""} />
                      {syncing ? "更新中..." : syncPending ? "更新待确认" : "更新行情"}
                    </button>

                    {syncPending && (
                      <button
                        className="btn"
                        onClick={() => void handleCheckSyncStatus()}
                        disabled={syncChecking}
                        title="查看更新进度"
                      >
                        <RefreshCw size={13} className={syncChecking ? "spin" : ""} />
                        {syncChecking ? "查询中..." : "刷新状态"}
                      </button>
                    )}

                    {syncPending && syncTrackUnmatched && (
                      <button
                        className="btn btn-ghost"
                        onClick={handleClearSyncPending}
                        title="核对上次更新时间后手动解除待确认状态"
                      >
                        清除待确认状态
                      </button>
                    )}

                    {!hasDemo ? (
                      <button className="btn" onClick={handleLoadDemo} disabled={demoBusy}>
                        <Database size={13} />
                        导入演示数据
                      </button>
                    ) : (
                      <button className="btn btn-danger" onClick={handleClearDemo} disabled={demoBusy}>
                        <Trash2 size={13} />
                        清空演示数据
                      </button>
                    )}
                  </>
                )}
              </>
            )}
          </div>
        </div>
      </header>

      {/* 主视图 Tab 导航（按服务模块开关动态显示，管理后台始终可见） */}
      <nav className="tabbar-wrap" aria-label="主导航">
        <button type="button" className="rail-logo home-logo" onClick={returnHome} aria-label="VPS 行情雷达，返回首页">
          <img src="/favicon.svg" width={32} height={32} alt="" /> VPS 行情雷达
        </button>
        <div
          ref={tabStrip}
          id="page-tabs"
          className={`tabbar${navOpen ? " is-open" : ""}`}
          onClick={() => setNavOpen(false)}
        >
          {isTabVisibleInNav("overview") && (
            <button
              className={`tab-btn ${activeTab === "overview" ? "active" : ""}`}
              onClick={() => handleSelectTab("overview")}
            >
              <Activity size={14} />
              总览预警
              {overview && unreadCount > 0 && alertsReadCap.use_server_storage && (
                <span className="tab-badge">{unreadCount}</span>
              )}
            </button>
          )}

          {isTabVisibleInNav("trends") && (
            <button
              className={`tab-btn ${activeTab === "trends" ? "active" : ""}`}
              onClick={() => handleSelectTab("trends")}
            >
              <TrendingUp size={14} />
              价格趋势
            </button>
          )}

          {isTabVisibleInNav("deals") && (
            <button className={activeTab === "deals" ? "tab-btn active" : "tab-btn"} onClick={() => handleSelectTab("deals")}>
              <Tags size={14} /> 捡漏中心
            </button>
          )}
          {isTabVisibleInNav("traders") && (
            <button
              className={`tab-btn ${activeTab === "traders" ? "active" : ""}`}
              onClick={() => handleSelectTab("traders")}
            >
              <ShieldAlert size={14} />
              倒手雷达榜
            </button>
          )}

          {isTabVisibleInNav("timeline") && (
            <button
              className={`tab-btn ${activeTab === "timeline" ? "active" : ""}`}
              onClick={() => handleSelectTab("timeline")}
            >
              <UserSearch size={14} />
              查人时间线
            </button>
          )}

          {isTabVisibleInNav("watchlist") && (
            <button
              className={`tab-btn ${activeTab === "watchlist" ? "active" : ""}`}
              onClick={() => handleSelectTab("watchlist")}
            >
              <Star size={14} />
              我的关注
            </button>
          )}

          {isTabVisibleInNav("assets") && (
            <button className={activeTab === "assets" ? "tab-btn active" : "tab-btn"} onClick={() => handleSelectTab("assets")}>
              <Wallet size={14}/> 我的资产
            </button>
          )}
          {isTabVisibleInNav("calculator") && (
            <button
              className={`tab-btn ${activeTab === "calculator" ? "active" : ""}`}
              onClick={() => handleSelectTab("calculator")}
            >
              <Calculator size={14} />
              残值计算器
            </button>
          )}

          <button
            className={`tab-btn ${activeTab === "admin" ? "active" : ""}`}
            onClick={() => handleSelectTab("admin")}
          >
            <Settings size={14} />
            管理后台
          </button>
        </div>
        <button
          className="mobile-nav-toggle"
          type="button"
          aria-label={navOpen ? "收起导航" : "展开全部导航"}
          aria-expanded={navOpen}
          aria-controls="page-tabs"
          onClick={() => setNavOpen(!navOpen)}
        >
          <ChevronDown size={18} />
        </button>
      </nav>

      {/* 内容区 */}
      <main className="main-content">
        {toast && (
          <div className={`toast-banner ${toast.isError ? "error" : ""}`}>
            <span>{toast.text}</span>
            <button className="btn btn-ghost btn-sm" onClick={() => setToast(null)}>
              关闭
            </button>
          </div>
        )}

        {servicesSyncWarning && (
          <div className="toast-banner error" role="alert">
            <span>{servicesSyncWarning}</span>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              onClick={refreshServicesStatus}
            >
              <RefreshCw size={12} />
              重试
            </button>
          </div>
        )}

        {activeRenderMode === "booting" ? (
          <LoadingRows label="正在加载行情" />
        ) : activeRenderMode === "blocked_disabled" || activeRenderMode === "blocked_admin_only" ? (
          <div className="boot-state-wrap">
            <div className="panel boot-state-card svc-blocked-card">
              <div
                className={`boot-state-icon ${
                  activeRenderMode === "blocked_disabled" ? "error" : "warn"
                }`}
              >
                {activeRenderMode === "blocked_disabled" ? <Ban size={24} /> : <Lock size={24} />}
              </div>
              <h2 className="boot-state-title">
                {activeRenderMode === "blocked_disabled"
                  ? `「${TAB_LABELS[activeTab]}」已暂停使用`
                  : `「${TAB_LABELS[activeTab]}」当前仅限管理员访问`}
              </h2>
              <p className="boot-state-desc">
                {firstAvailableTab ? "请切换到其他页面。" : "暂无可用页面。"}
                管理员可前往管理后台登录或调整设置。
              </p>
              <div className="svc-blocked-actions">
                {firstAvailableTab !== null && (
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => handleSelectTab(firstAvailableTab)}
                  >
                    切换到可用页面（{TAB_LABELS[firstAvailableTab]}）
                  </button>
                )}
                <button
                  type="button"
                  className={firstAvailableTab === null ? "btn btn-primary" : "btn"}
                  onClick={() => handleSelectTab("admin")}
                >
                  <Settings size={14} />
                  前往管理后台
                </button>
                <button type="button" className="btn btn-ghost" onClick={refreshServicesStatus}>
                  <RefreshCw size={14} />
                  刷新状态
                </button>
              </div>
            </div>
          </div>
        ) : (
          <>
            {activeTab === "overview" && (
              <OverviewTab
                mode={effectiveMode}
                publicMode={publicMode}
                overview={overview}
                overviewLoading={overviewLoading}
                overviewError={overviewError}
                onRetryOverview={bumpAll}
                alertsReadCap={alertsReadCap}
                showDigest={digestCardVisible}
                localWatch={!watchlistCap.use_server_storage}
                onOpenDeals={resolveTabAccessState("deals", servicesStatus) === "ok" ? () => handleSelectTab("deals") : undefined}
                onOpenWatch={resolveTabAccessState("watchlist", servicesStatus) === "ok" ? () => handleSelectTab("watchlist") : undefined}
                refreshKey={refreshKey}
                prefsVersion={prefsVersion}
                onNavigateSku={navigateToSku}
                onNavigateUser={navigateToUser}
                onAlertsChanged={bumpAll}
                onNotify={notify}
              />
            )}

            {activeTab !== "overview" && (
              <TabErrorBoundary resetKey={activeTab}>
                <Suspense fallback={<LoadingRows />}>
                  {activeTab === "deals" && <DealsTab key={effectiveMode} mode={effectiveMode} refreshKey={refreshKey}
                    watchCap={watchlistCap} onNotify={notify} onWatch={() => setPrefsVersion(v => v + 1)}
                    onSku={navigateToSku} onUser={navigateToUser} onEstimate={handleOpenCalculator} />}
                  {activeTab === "trends" && (
                    <TrendTab
                      mode={effectiveMode}
                      publicMode={publicMode}
                      isAdmin={Boolean(servicesStatus?.is_admin)}
                      watchlistCap={watchlistCap}
                      theme={theme}
                      initialVendor={trendVendor}
                      initialSkuKey={trendSku}
                      initialDays={trendDays}
                      initialMetric={trendMetric}
                      onMetricChange={metric => updateMarket(effectiveMode, metric)}
                      initialCompareSkus={trendCompareSkus}
                      refreshKey={refreshKey}
                      prefsVersion={prefsVersion}
                      onRouteChange={handleTrendRouteChange}
                      onNavigateUser={navigateToUser}
                      onOpenCalculator={handleOpenCalculator}
                      onWatchChanged={handlePrefsChanged}
                      onDataChanged={bumpAll}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "traders" && (
                    <TradersTab
                      mode={effectiveMode}
                      publicMode={publicMode}
                      watchlistCap={watchlistCap}
                      refreshKey={refreshKey}
                      prefsVersion={prefsVersion}
                      onWatchChanged={handlePrefsChanged}
                      onNavigateUser={navigateToUser}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "timeline" && (
                    <UserTimelineTab
                      mode={effectiveMode}
                      publicMode={publicMode}
                      watchlistCap={watchlistCap}
                      theme={theme}
                      selectedUser={selectedUser}
                      refreshKey={refreshKey}
                      onSelectUser={handleSelectUser}
                      onNavigateSku={navigateToSku}
                      onWatchChanged={handlePrefsChanged}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "watchlist" && (
                    <WatchlistTab key={effectiveMode + String(watchlistCap?.use_server_storage)}
                      mode={effectiveMode}
                      publicMode={publicMode}
                      watchlistCap={watchlistCap}
                      serviceRevision={servicesStatus?.revision ?? 0}
                      refreshKey={refreshKey}
                      prefsVersion={prefsVersion}
                      onPrefsChanged={handlePrefsChanged}
                      onNavigateSku={navigateToSku}
                      onCompareSkus={navigateToCompareSkus}
                      onNavigateUser={navigateToUser}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "assets" && <AssetsTab key={String(servicesStatus?.is_admin)}
                    admin={!!servicesStatus?.is_admin} refreshKey={refreshKey} onNotify={notify}/>}
                  {activeTab === "calculator" && (
                    <CalculatorTab
                      mode={effectiveMode}
                      prefill={calcPrefill}
                      refreshKey={refreshKey}
                      onNavigateSku={navigateToSku}
                      onNotify={notify}
                    />
                  )}

                  {activeTab === "admin" && (
                    <AdminTab
                      publicMode={publicMode}
                      overview={overview}
                      syncBusy={syncing}
                      syncPending={syncPending}
                      syncTrackUnmatched={syncTrackUnmatched}
                      syncPendingNotice={syncPendingNotice}
                      syncChecking={syncChecking}
                      onSyncRss={handleSyncRss}
                      onCheckSyncStatus={handleCheckSyncStatus}
                      onClearSyncPending={handleClearSyncPending}
                      onSyncOpStateObserved={applyServerSyncState}
                      onDataChanged={bumpAll}
                      onServicePolicyChanged={handleServicePolicyChanged}
                      onAuthChanged={handleAuthChanged}
                      onNotify={notify}
                    />
                  )}
                </Suspense>
              </TabErrorBoundary>
            )}
          </>
        )}
      </main>

      <BackToTop />
      <footer className="site-footer">
        <div className="site-footer-inner">
          <span>
            数据来自 NodeSeek 公开交易帖。评分和标签仅供参考，不代表对用户的定性。
          </span>
        </div>
      </footer>
    </div>
  );
}
