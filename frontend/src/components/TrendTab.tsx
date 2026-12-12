import { SavePost } from "./SavedPosts";
import { BackToTop, LoadingRows, EmptyState } from "./PageFeedback";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Calculator,
  Check,
  Edit3,
  ExternalLink,
  GitCompare,
  Plus,
  Search,
  ShieldCheck,
  Star,
  TrendingUp,
  X,
} from "lucide-react";
import {
  api,
  formatCny,
  formatDateTime,
  formatShortDate,
  isAbortError,
  priceModeLabel,
} from "../api";
import { localPrefs } from "../storage";
import { getChartThemePalette, type ThemeMode } from "../theme";
import type {
  AdminTradeRecordDetail,
  AdminTradeRecordResetResponse,
  AdminTradeRecordUpdateResponse,
  CalculatorPrefill,
  DataMode,
  PriceMetric,
  SkuCompareResponse,
  SkuSortKey,
  SkuSummary,
  SkuTrendResponse,
  TradeRecordItem,
  TrendDays,
  VendorMeta,
  WatchlistCapability,
} from "../types";
import { escapeHtml, safeHttpUrl } from "../utils/sanitize";
import { formatManualBadgeTitle } from "../utils/tradeRecordEdit";
import { EChartBox, type RadarChartOption } from "./EChartBox";
import { ManualTradeRecordsModal } from "./ManualTradeRecordsModal";
import { TradeRecordEditModal } from "./TradeRecordEditModal";

const TREND_DAYS_OPTIONS: { value: TrendDays; label: string }[] = [
  { value: 7, label: "7D" },
  { value: 30, label: "30D" },
  { value: 90, label: "90D" },
  { value: 0, label: "全部" },
];

const ISO_TZ_SUFFIX_RE = /(?:[zZ]|[+-]\d{2}:?\d{2})$/;

/**
 * 将后端返回的 ISO 时间戳统一解析为毫秒数：
 * - 显式含 Z 或 ±HH:MM / ±HHMM 偏移时直接交由 Date.parse（规避 ECharts 5.6 对 +05:45 等非整点偏移解析偏差）；
 * - 缺少时区后缀时默认按 UTC 补 Z，与后端 parse_iso_datetime 口径严格一致。
 */
function parseIsoToMs(iso: string): number {
  const trimmed = iso.trim();
  if (!trimmed) return Number.NaN;
  const normalized = ISO_TZ_SUFFIX_RE.test(trimmed) ? trimmed : `${trimmed}Z`;
  return Date.parse(normalized);
}

function createAxisDateFormatter(timeZone?: string): (value: number) => string {
  const tz = timeZone?.trim() || "Asia/Shanghai";
  let dtf: Intl.DateTimeFormat | null = null;
  try {
    dtf = new Intl.DateTimeFormat("zh-CN", {
      timeZone: tz,
      month: "2-digit",
      day: "2-digit",
    });
  } catch {
    try {
      dtf = new Intl.DateTimeFormat("zh-CN", {
        timeZone: "Asia/Shanghai",
        month: "2-digit",
        day: "2-digit",
      });
    } catch {
      dtf = null;
    }
  }
  return (value: number) => {
    if (!Number.isFinite(value)) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    if (dtf) {
      try {
        return dtf.format(date);
      } catch {
        // fallback below
      }
    }
    const pad = (n: number) => String(n).padStart(2, "0");
    return `${pad(date.getMonth() + 1)}/${pad(date.getDate())}`;
  };
}

export function filterTrades(records: TradeRecordItem[], direction: string, order: string, hideClosed: boolean, metric: PriceMetric) {
  const price = metric === "ask_price" ? "ask_price_cny" : "net_premium_cny";
  const rows = records.filter(r => (!hideClosed || r.trade_status !== "closed") &&
    (direction === "all" || (direction === "sell" ? r.direction === "sell" && r.trade_status === "active" && r.open !== false : r.direction === "buy")));
  return rows.sort((a, b) => {
    // 缺价固定排在最后，价格相同时优先展示新帖。
    if (order === "asc" || order === "desc") {
      const x = a[price], y = b[price];
      if (x == null && y != null) return 1;
      if (y == null && x != null) return -1;
      if (x != null && y != null && x !== y) return order === "asc" ? x - y : y - x;
    }
    const time = (r: TradeRecordItem) => parseIsoToMs(r.pub_date) || 0;
    return order === "oldest" ? time(a) - time(b) : time(b) - time(a);
  });
}

export interface TrendRecordsTableProps {
  records: TradeRecordItem[];
  skuKey: string;
  isAdmin: boolean;
  onNavigateUser: (creator: string) => void;
  onOpenCalculator?: (prefill: CalculatorPrefill) => void;
  onEditRecord?: (record: TradeRecordItem) => void;
}

export function TrendRecordsTable({
  records,
  skuKey,
  isAdmin,
  onNavigateUser,
  onOpenCalculator,
  onEditRecord,
}: TrendRecordsTableProps) {
  const showActions = Boolean(onOpenCalculator || isAdmin);
  return (
    <div className="table-wrap">
      <table className="data-table record-cards">
        <thead>
          <tr>
            <th>交易信息</th>
            <th>作者</th>
            <th>净溢价</th>
            <th>一口价</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          {records.map((rec) => {
            const safeHref = safeHttpUrl(rec.link);
            const isClosed = rec.trade_status === "closed";
            // 与采集端使用同一口径，避免把剩余价值的自然衰减当作卖家降价。
            const quote = rec.price_mode === "total" ? rec.ask_price_cny : rec.net_premium_cny;
            return (
              <tr key={rec.post_id} className={isClosed ? "trade-row-closed" : undefined}>
                <td>
                  <div className="tag-row record-meta">
                    {formatShortDate(rec.pub_date)}
                    <span
                      className={`badge ${
                        rec.direction === "sell"
                          ? "badge-sell"
                          : rec.direction === "buy"
                            ? "badge-buy"
                            : "badge-neutral"
                      }`}
                    >
                      {rec.direction === "sell" ? "挂单" : rec.direction === "buy" ? "求购" : "未知"}
                    </span>
                    {!isClosed && rec.open === false && <span className="badge badge-closed">已到期</span>}
                    {isClosed && (
                      <span className="badge badge-closed">
                        {rec.direction === "buy" ? "已收" : rec.direction === "sell" ? "已出" : "已完结"}
                      </span>
                    )}
                  </div>
                  <div className="trade-record-title-cell">
                    {safeHref ? (
                      <a
                        href={safeHref}
                        target="_blank"
                        rel="noreferrer noopener"
                        style={{ color: "var(--text-primary)" }}
                      >
                        {rec.title} <ExternalLink size={11} style={{ verticalAlign: "middle", opacity: 0.7 }} />
                      </a>
                    ) : (
                      <span style={{ color: "var(--text-primary)" }}>{rec.title}</span>
                    )}
                    {isAdmin && rec.manual_override && (
                      <span
                        className="badge badge-manual"
                        title={formatManualBadgeTitle(rec, formatDateTime)}
                      >
                        人工校准
                      </span>
                    )}
                  </div>
                  {!isClosed && rec.previous_quote_cny != null && quote != null && (
                    <small className="status-text-ok">
                      {rec.price_mode === "total" ? "总价" : "净溢价"} <s>{formatCny(rec.previous_quote_cny)}</s>
                      {" → "}{formatCny(quote)} · 降 {formatCny(rec.previous_quote_cny - quote)}
                    </small>
                  )}
                  {!!rec.quote_history?.length && <details className="quote-timeline">
                    <summary>改价 {rec.quote_history.length} 次</summary>
                    {rec.quote_history.slice().reverse().map((change, i) => <div key={i}>
                      {formatShortDate(change.at)} · {formatCny(change.before)} → {formatCny(change.after)}
                    </div>)}
                  </details>}
                  <details className="record-extra">
                    <summary>{priceModeLabel(rec.price_mode)} · 详情</summary>
                    <div>到期日：{rec.expire_date || "未注明"}</div>
                    <div>交割：{rec.transfer_type || "未注明"}</div>
                    <div>剩余价值：{formatCny(rec.residual_value_cny)}</div>
                  </details>
                </td>
                <td data-label="作者">
                  <button className="link-btn" onClick={() => onNavigateUser(rec.creator)}>
                    {rec.creator}
                  </button>
                </td>
                <td data-label="净溢价" className="mono" style={{ fontWeight: 600, color: "var(--accent-cyan)" }}>
                  {formatCny(rec.net_premium_cny, true)}
                </td>
                <td data-label="一口价" className="mono">{formatCny(rec.ask_price_cny)}</td>
                <td className="record-actions">
                  <SavePost row={{...rec,sku_key:skuKey}}/>
                  {safeHref && <a href={safeHref} target="_blank" rel="noopener noreferrer">原帖 ↗</a>}
                  {showActions && <details>
                    <summary>更多</summary>
                    <div>
                      {onOpenCalculator && (
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          onClick={() =>
                            onOpenCalculator({
                              price_mode: rec.price_mode, net_premium_cny: rec.net_premium_cny,
                              sku_key: skuKey, post_id: rec.post_id, is_demo: Number(rec.is_demo),
                              ask_price_cny: rec.ask_price_cny,
                              expire_date: rec.expire_date,
                              renew_price: rec.renew_price,
                              renew_currency: rec.renew_currency,
                              billing_cycle: rec.billing_cycle,
                              title: rec.title,
                            })
                          }
                        >
                          <Calculator size={12} />
                          算残值
                        </button>
                      )}
                      {isAdmin && onEditRecord && (
                        <button
                          type="button"
                          className="btn btn-sm btn-ghost"
                          onClick={() => onEditRecord(rec)}
                        >
                          <Edit3 size={12} />
                          修正
                        </button>
                      )}
                    </div>
                  </details>}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}

interface TrendTabProps {
  mode: DataMode;
  publicMode: boolean;
  isAdmin?: boolean;
  watchlistCap?: WatchlistCapability;
  theme: ThemeMode;
  initialVendor: string;
  initialSkuKey: string | null;
  initialDays?: TrendDays;
  initialMetric?: PriceMetric;
  onMetricChange?: (metric: PriceMetric) => void;
  initialCompareSkus?: string[];
  refreshKey: number;
  prefsVersion?: number;
  onRouteChange?: (
    next: { vendor: string; sku: string | null; days?: TrendDays; compare?: string[] },
    historyMode?: "push" | "replace"
  ) => void;
  onNavigateUser: (creator: string) => void;
  onOpenCalculator?: (prefill: CalculatorPrefill) => void;
  onWatchChanged?: () => void;
  onDataChanged?: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

export function TrendTab({
  mode,
  publicMode,
  isAdmin = false,
  watchlistCap,
  theme,
  initialVendor,
  initialSkuKey,
  initialDays = 90,
  initialMetric = "net_premium",
  onMetricChange,
  initialCompareSkus = [],
  refreshKey,
  prefsVersion = 0,
  onRouteChange,
  onNavigateUser,
  onOpenCalculator,
  onWatchChanged,
  onDataChanged,
  onNotify,
}: TrendTabProps) {
  const effectiveWatchlistCap: WatchlistCapability = watchlistCap ?? {
    readable: true,
    can_create: !publicMode,
    can_import: !publicMode,
    can_delete: !publicMode,
    use_server_storage: !publicMode,
  };
  const useLocalWatchlist = !effectiveWatchlistCap.use_server_storage;

  // 小屏用原生对话框管理焦点和 Escape；两种布局共享选择和对比状态。
  const picker = useRef<HTMLDialogElement>(null);
  const fullscreen = useRef<HTMLDialogElement>(null);
  const [expandedChart, setExpandedChart] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const skuList = useRef<HTMLDivElement>(null);
  const [recentOnly, setRecentOnly] = useState(false);
  const detailPane = useRef<HTMLDivElement>(null);
  const [compact, setCompact] = useState(() => typeof window !== "undefined" && Boolean(window.matchMedia?.("(max-width: 1024px)").matches));
  useEffect(() => {
    const media = window.matchMedia?.("(max-width: 1024px)");
    if (!media) return;
    const resize = () => setCompact(media.matches);
    media.addEventListener("change", resize);
    return () => media.removeEventListener("change", resize);
  }, []);

  const [vendors, setVendors] = useState<VendorMeta[]>([]);
  const [selectedVendor, setSelectedVendor] = useState<string>(initialVendor || "ALL");
  const [skus, setSkus] = useState<SkuSummary[]>([]);
  const [skusLoadedKey, setSkusLoadedKey] = useState<string | null>(null);
  const [loadingSkus, setLoadingSkus] = useState(false);
  const [skusError, setSkusError] = useState<string | null>(null);
  const [watchedSkus, setWatchedSkus] = useState<Set<string>>(() => localPrefs.getWatchedSkus());
  const [selectedSku, setSelectedSku] = useState<string | null>(initialSkuKey);
  const [localMetric, setLocalMetric] = useState<PriceMetric>(initialMetric);
  const metric = onMetricChange ? initialMetric : localMetric;
  const setMetric = onMetricChange ?? setLocalMetric;
  const [days, setDays] = useState<TrendDays>(initialDays);
  const [skuSearch, setSkuSearch] = useState("");
  const [skuSort, setSkuSort] = useState<SkuSortKey>("count");
  const [onlyWatchedSkus, setOnlyWatchedSkus] = useState(false);
  const [direction, setDirection] = useState("all");
  const [order, setOrder] = useState("latest");
  const [hideClosedRecords, setHideClosedRecords] = useState(false);
  const [trend, setTrend] = useState<SkuTrendResponse | null>(null);
  const [trendLoadedKey, setTrendLoadedKey] = useState<string | null>(null);
  const [loadingTrend, setLoadingTrend] = useState(false);
  const [trendError, setTrendError] = useState<string | null>(null);
  const [watchBusy, setWatchBusy] = useState(false);
  const [editingTarget, setEditingTarget] = useState<{
    record: TradeRecordItem;
    skuKey: string;
    skuLabel: string;
    vendor: string;
  } | null>(null);
  const [showManualModal, setShowManualModal] = useState(false);
  const [localRefreshTick, setLocalRefreshTick] = useState(0);

  const [compareSkus, setCompareSkus] = useState<string[]>(() => initialCompareSkus.slice(0, 4));
  const [compareMode, setCompareMode] = useState<boolean>(() => initialCompareSkus.length >= 2);
  const [compareData, setCompareData] = useState<SkuCompareResponse | null>(null);
  const [compareLoadedKey, setCompareLoadedKey] = useState<string | null>(null);
  const [loadingCompare, setLoadingCompare] = useState(false);
  const [compareError, setCompareError] = useState<string | null>(null);

  const compareSkusRef = useRef<string[]>(compareSkus);
  compareSkusRef.current = compareSkus;
  const compareModeRef = useRef<boolean>(compareMode);
  compareModeRef.current = compareMode;

  const currentListKey = `${mode}|${selectedVendor}`;
  const isSkuListReady = !loadingSkus && skusLoadedKey === currentListKey;

  const selectedVendorRef = useRef<string>(selectedVendor);
  selectedVendorRef.current = selectedVendor;

  const selectedSkuRef = useRef<string | null>(selectedSku);
  selectedSkuRef.current = selectedSku;

  const daysRef = useRef<TrendDays>(days);
  daysRef.current = days;

  const onRouteChangeRef = useRef(onRouteChange);
  onRouteChangeRef.current = onRouteChange;

  useEffect(() => {
    const controller = new AbortController();
    api
      .getVendors(controller.signal)
      .then((res) => {
        setVendors(res.vendors);
        const curVendor = selectedVendorRef.current;
        if (curVendor !== "ALL" && !res.vendors.some((v) => v.name === curVendor)) {
          setSelectedVendor("ALL");
          selectedVendorRef.current = "ALL";
          onRouteChangeRef.current?.({ vendor: "ALL", sku: selectedSkuRef.current }, "replace");
        }
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        onNotify(err instanceof Error ? err.message : "加载商家列表失败", true);
      });
    return () => {
      controller.abort();
    };
  }, [refreshKey, onNotify]);

  // 同步外部偏好导入引起的本地关注变化
  useEffect(() => {
    setWatchedSkus(localPrefs.getWatchedSkus());
  }, [prefsVersion]);

  // 外部路由变更（如导航直达、关注页对比跳转或浏览器前进/后退）原子同步 vendor、sku、days 与 compare
  const initialCompareKey = initialCompareSkus.join(",");
  useEffect(() => {
    const nextVendor = initialVendor || "ALL";
    if (nextVendor !== selectedVendorRef.current) {
      setSelectedVendor(nextVendor);
      selectedVendorRef.current = nextVendor;
    }
    if (initialSkuKey !== selectedSkuRef.current) {
      setSelectedSku(initialSkuKey);
      selectedSkuRef.current = initialSkuKey;
    }
    if (initialDays !== daysRef.current) {
      setDays(initialDays);
      daysRef.current = initialDays;
    }
    const nextCompare = initialCompareKey ? initialCompareKey.split(",").filter(Boolean).slice(0, 4) : [];
    if (nextCompare.join(",") !== compareSkusRef.current.join(",")) {
      setCompareSkus(nextCompare);
      compareSkusRef.current = nextCompare;
      const shouldCompare = nextCompare.length >= 2;
      setCompareMode(shouldCompare);
      compareModeRef.current = shouldCompare;
    }
  }, [initialVendor, initialSkuKey, initialDays, initialCompareKey]);

  useEffect(() => {
    const controller = new AbortController();
    const expectedVendor = selectedVendor;
    const expectedSkuAtStart = selectedSkuRef.current;
    const listKey = `${mode}|${expectedVendor}`;

    setLoadingSkus(true);
    setSkusError(null);

    const isStillCurrentTarget = () =>
      !controller.signal.aborted &&
      selectedVendorRef.current === expectedVendor &&
      selectedSkuRef.current === expectedSkuAtStart;

    const loadSkus = async () => {
      try {
        const res = await api.getSkus(mode, expectedVendor, controller.signal);
        if (controller.signal.aborted || selectedVendorRef.current !== expectedVendor) return;

        const curSku = selectedSkuRef.current;
        const existsInCurrent = Boolean(curSku && res.items.some((s) => s.sku_key === curSku));

        // 若外部/历史恢复了非空 SKU 且不在当前商家下，先向全量列表校验该 SKU 是否有效，避免被回退项覆盖
        if (curSku && !existsInCurrent && expectedVendor !== "ALL") {
          const allRes = await api.getSkus(mode, "ALL", controller.signal);
          // 异步写回前严格复核：未中止且当前 vendor 与 sku 仍等于发起校验时的目标
          if (!isStillCurrentTarget()) return;

          const matched = allRes.items.find((s) => s.sku_key === curSku);
          if (matched) {
            const matchedVendor = matched.vendor || "ALL";
            setSelectedVendor(matchedVendor);
            selectedVendorRef.current = matchedVendor;
            setSkus(
              matchedVendor === "ALL"
                ? allRes.items
                : allRes.items.filter((s) => s.vendor === matchedVendor)
            );
            setSkusLoadedKey(`${mode}|${matchedVendor}`);
            onRouteChangeRef.current?.({ vendor: matchedVendor, sku: curSku }, "replace");
            return;
          }
        }

        if (controller.signal.aborted || selectedVendorRef.current !== expectedVendor) return;

        setSkus(res.items);
        setSkusLoadedKey(listKey);

        if (res.items.length === 0) {
          if (isStillCurrentTarget()) {
            setSelectedSku(null);
            selectedSkuRef.current = null;
            setTrend(null);
            onRouteChangeRef.current?.({ vendor: expectedVendor, sku: null }, "replace");
          }
          return;
        }

        if (!existsInCurrent && isStillCurrentTarget()) {
          const fallbackKey = res.items[0].sku_key;
          setSelectedSku(fallbackKey);
          selectedSkuRef.current = fallbackKey;
          onRouteChangeRef.current?.({ vendor: expectedVendor, sku: fallbackKey }, "replace");
        }
      } catch (err) {
        if (isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "加载机型列表失败";
        setSkus([]);
        setSkusLoadedKey(null);
        setSkusError(msg);
        onNotify(msg, true);
      } finally {
        if (!controller.signal.aborted) {
          setLoadingSkus(false);
        }
      }
    };

    void loadSkus();
    return () => {
      controller.abort();
    };
  }, [mode, selectedVendor, refreshKey, localRefreshTick, onNotify]);

  useEffect(() => {
    if (compareMode || !selectedSku) {
      if (!selectedSku) {
        setTrend(null);
        setTrendLoadedKey(null);
        setTrendError(null);
      }
      setLoadingTrend(false);
      return;
    }
    const controller = new AbortController();
    const requestKey = `${selectedSku}|${mode}|${metric}|${days}`;
    setLoadingTrend(true);
    setTrendError(null);
    api
      .getSkuTrend(selectedSku, mode, metric, days, controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        setTrend(res);
        setTrendLoadedKey(requestKey);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "加载机型价格趋势失败";
        setTrend(null);
        setTrendLoadedKey(null);
        setTrendError(msg);
        onNotify(msg, true);
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoadingTrend(false);
        }
      });
    return () => {
      controller.abort();
    };
  }, [compareMode, selectedSku, mode, metric, days, refreshKey, localRefreshTick, onNotify]);

  const compareRequestKey =
    compareMode && compareSkus.length >= 2
      ? `${compareSkus.join(",")}|${mode}|${metric}|${days}`
      : null;

  useEffect(() => {
    if (!compareMode || compareSkus.length < 2) {
      setLoadingCompare(false);
      return;
    }
    const controller = new AbortController();
    const reqKey = `${compareSkus.join(",")}|${mode}|${metric}|${days}`;
    setLoadingCompare(true);
    setCompareError(null);
    api
      .getSkusCompare(compareSkus, mode, metric, days, controller.signal)
      .then((res) => {
        if (controller.signal.aborted) return;
        setCompareData(res);
        setCompareLoadedKey(reqKey);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "机型对比加载失败";
        setCompareData(null);
        setCompareLoadedKey(null);
        setCompareError(msg);
        onNotify(msg, true);
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoadingCompare(false);
        }
      });
    return () => {
      controller.abort();
    };
  }, [compareMode, compareSkus, mode, metric, days, refreshKey, localRefreshTick, onNotify]);

  const activeCompare =
    compareMode && compareData && compareRequestKey && compareLoadedKey === compareRequestKey
      ? compareData
      : null;
  const hasCompareChartData = Boolean(
    activeCompare &&
      activeCompare.series.some(
        (s) => s.ask_daily_median.length > 0 || s.bid_daily_median.length > 0
      )
  );

  const currentTrendKey = selectedSku ? `${selectedSku}|${mode}|${metric}|${days}` : null;
  const isTrendMatched = Boolean(
    trend &&
      selectedSku &&
      currentTrendKey &&
      trendLoadedKey === currentTrendKey &&
      trend.sku.sku_key === selectedSku
  );
  const activeTrend = isTrendMatched ? trend : null;
  const hasChartData = Boolean(
    activeTrend &&
      activeTrend.ask_points.length +
        activeTrend.bid_points.length +
        activeTrend.ask_daily_median.length +
        activeTrend.bid_daily_median.length >
        0
  );

  const isCurrentWatched = activeTrend
    ? useLocalWatchlist
      ? watchedSkus.has(activeTrend.sku.sku_key)
      : Boolean(activeTrend.sku.is_watched)
    : false;
  const canToggleCurrentWatch = useLocalWatchlist
    ? true
    : isCurrentWatched
      ? effectiveWatchlistCap.can_delete
      : effectiveWatchlistCap.can_create;

  const toggleWatchSku = async () => {
    if (!activeTrend || watchBusy || loadingTrend) return;
    const skuKey = activeTrend.sku.sku_key;
    const skuLabel = activeTrend.sku.sku_label;

    if (useLocalWatchlist) {
      try {
        const nextWatched = localPrefs.toggleWatchedSku(skuKey);
        setWatchedSkus(localPrefs.getWatchedSkus());
        onWatchChanged?.();
        onNotify(nextWatched ? `已关注 ${skuLabel}` : `已取消关注 ${skuLabel}`);
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "保存机型关注状态失败，请检查浏览器存储权限", true);
      }
      return;
    }

    const nextWatched = !isCurrentWatched;
    if (nextWatched && !effectiveWatchlistCap.can_create) {
      onNotify("暂时无法添加关注", true);
      return;
    }
    if (!nextWatched && !effectiveWatchlistCap.can_delete) {
      onNotify("暂时无法取消关注", true);
      return;
    }
    setWatchBusy(true);
    try {
      if (nextWatched) {
        await api.addWatch("sku", skuKey, skuLabel);
      } else {
        await api.removeWatch("sku", skuKey);
      }
      setTrend((prev) =>
        prev && prev.sku.sku_key === skuKey
          ? { ...prev, sku: { ...prev.sku, is_watched: nextWatched } }
          : prev
      );
      setSkus((prev) =>
        prev.map((s) => (s.sku_key === skuKey ? { ...s, is_watched: nextWatched } : s))
      );
      onWatchChanged?.();
      onNotify(nextWatched ? `已关注 ${skuLabel}` : `已取消关注 ${skuLabel}`);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "更新机型关注状态失败", true);
    } finally {
      setWatchBusy(false);
    }
  };

  const handleSelectVendor = (vendorName: string) => {
    if (vendorName === selectedVendor) return;
    setSelectedVendor(vendorName);
    selectedVendorRef.current = vendorName;
    setSelectedSku(null);
    selectedSkuRef.current = null;
    onRouteChange?.({ vendor: vendorName, sku: null, days }, "push");
  };

  const handleSelectSku = (skuKey: string) => {
    // 仅允许操作与当前商家/模式一致的已就绪列表，杜绝写入混合路由
    if (!isSkuListReady) return;
    setCompareMode(false);
    compareModeRef.current = false;
    picker.current?.close();
    setSelectedSku(skuKey);
    selectedSkuRef.current = skuKey;
    onRouteChange?.({ vendor: selectedVendor, sku: skuKey, days, compare: [] }, "push");
  };

  const handleToggleCompareSku = (skuKey: string) => {
    const prev = compareSkusRef.current;
    let next: string[];
    if (prev.includes(skuKey)) {
      next = prev.filter((k) => k !== skuKey);
    } else {
      if (prev.length >= 4) {
        onNotify("最多支持同时对比 4 款机型，请先取消一款再添加", true);
        return;
      }
      next = [...prev, skuKey];
    }
    compareSkusRef.current = next;
    setCompareSkus(next);
    if (compareModeRef.current && next.length < 2) {
      compareModeRef.current = false;
      setCompareMode(false);
      onRouteChange?.({ vendor: selectedVendor, sku: selectedSku, days, compare: [] }, "replace");
    } else if (compareModeRef.current) {
      onRouteChange?.({ vendor: selectedVendor, sku: selectedSku, days, compare: next }, "replace");
    }
  };

  const handleEnterCompare = () => {
    if (compareSkus.length < 2) {
      onNotify("请至少勾选 2 款机型再开启同屏对比", true);
      return;
    }
    picker.current?.close();
    setCompareMode(true);
    compareModeRef.current = true;
    onRouteChange?.(
      { vendor: selectedVendor, sku: selectedSku, days, compare: compareSkus },
      "push"
    );
  };

  const handleClearCompare = () => {
    setCompareSkus([]);
    compareSkusRef.current = [];
    setCompareMode(false);
    compareModeRef.current = false;
    setCompareData(null);
    setCompareLoadedKey(null);
    onRouteChange?.({ vendor: selectedVendor, sku: selectedSku, days, compare: [] }, "push");
  };

  const handleExitCompareToSku = (skuKey: string, vendorName?: string) => {
    // 从较长的对比明细返回时，直接展示选中机型的报价和图表。
    window.scrollTo(0, 0);
    const nextVendor = vendorName || selectedVendor;
    setCompareMode(false);
    compareModeRef.current = false;
    if (vendorName && vendorName !== selectedVendor) {
      setSelectedVendor(nextVendor);
      selectedVendorRef.current = nextVendor;
    }
    setSelectedSku(skuKey);
    selectedSkuRef.current = skuKey;
    onRouteChange?.({ vendor: nextVendor, sku: skuKey, days, compare: [] }, "push");
  };

  const handleSelectDays = (nextDays: TrendDays) => {
    if (nextDays === days) return;
    setDays(nextDays);
    daysRef.current = nextDays;
    onRouteChange?.(
      {
        vendor: selectedVendor,
        sku: selectedSku,
        days: nextDays,
        compare: compareMode ? compareSkus : [],
      },
      "push"
    );
  };

  const [recordDay, setRecordDay] = useState("");
  useEffect(() => setRecordDay(""), [trendLoadedKey, mode, days, metric, selectedSku]);
  const handleChartPointClick = useCallback((params: unknown) => {
    const p = params as {
      seriesType?: string;
      data?: {
        raw?: {
          link?: string;
        };
      };
    };
    // 日线查看当天明细，散点仍可直达原帖。
    if (p?.seriesType === "line") {
      const day = (p.data as {dateLabel?: string})?.dateLabel;
      if (day) {
        fullscreen.current?.close();
        setDirection("all");
        setRecordDay(day);
        setHideClosedRecords(false);
        document.getElementById("daily-records")?.scrollIntoView({ block: "start" });
      }
      return;
    }
    if (p?.seriesType !== "scatter") return;
    const url = safeHttpUrl(p.data?.raw?.link);
    if (url) {
      window.open(url, "_blank", "noopener,noreferrer");
    }
  }, []);

  const recentKey = "radar.recent." + mode;
  const [recent, setRecent] = useState<string[]>([]);
  useEffect(() => {
    // 分模式记住最近查看的机型，列表只展示当前商家范围内仍然存在的条目。
    let ids: string[] = [];
    try {
      const raw = JSON.parse(localStorage.getItem(recentKey) || "[]");
      if (Array.isArray(raw)) ids = raw.filter(id => typeof id === "string");
    } catch { /* 禁用存储时仍可浏览 */ }
    const id = activeTrend?.sku.sku_key;
    if (id && !compareMode) {
      ids = [id, ...ids.filter(key => key !== id)].slice(0, 12);
      try { localStorage.setItem(recentKey, JSON.stringify(ids)); } catch { /* 忽略存储受限 */ }
    }
    setRecent(ids);
  }, [recentKey, activeTrend?.sku.sku_key, compareMode]);

  const visibleSkus = useMemo(() => {
    const q = skuSearch.trim().toLowerCase();
    const filtered = skus.filter((sku) => {
      if (recentOnly && !recent.includes(sku.sku_key)) return false;
      if (onlyWatchedSkus) {
        const isWatched = useLocalWatchlist ? watchedSkus.has(sku.sku_key) : Boolean(sku.is_watched);
        if (!isWatched) return false;
      }
      if (!q) return true;
      return (
        sku.sku_label.toLowerCase().includes(q) ||
        sku.sku_key.toLowerCase().includes(q) ||
        sku.vendor.toLowerCase().includes(q) ||
        (sku.region || "").toLowerCase().includes(q)
      );
    });

    const sorted = [...filtered];
    sorted.sort((a, b) => {
      if (recentOnly) return recent.indexOf(a.sku_key) - recent.indexOf(b.sku_key);
      const pinned = (sku: typeof a) => Number(useLocalWatchlist ? watchedSkus.has(sku.sku_key) : !!sku.is_watched);
      if (pinned(a) !== pinned(b)) return pinned(b) - pinned(a);
      if (skuSort === "latest") {
        const ta = parseIsoToMs(a.latest_pub_date || "");
        const tb = parseIsoToMs(b.latest_pub_date || "");
        const va = Number.isFinite(ta) ? ta : -Infinity;
        const vb = Number.isFinite(tb) ? tb : -Infinity;
        if (vb !== va) return vb - va;
        return b.total_count - a.total_count;
      }
      if (skuSort === "premium_desc" || skuSort === "premium_asc") {
        const pa = a.median_ask_premium_cny;
        const pb = b.median_ask_premium_cny;
        const aNull = pa === null || pa === undefined || !Number.isFinite(pa);
        const bNull = pb === null || pb === undefined || !Number.isFinite(pb);
        if (aNull && bNull) return b.total_count - a.total_count;
        if (aNull) return 1;
        if (bNull) return -1;
        const diff = skuSort === "premium_desc" ? pb - pa : pa - pb;
        if (diff !== 0) return diff;
        return b.total_count - a.total_count;
      }
      // count: 保持热度优先
      if (b.total_count !== a.total_count) return b.total_count - a.total_count;
      return a.sku_label.localeCompare(b.sku_label);
    });
    return sorted;
  }, [skus, skuSearch, skuSort, onlyWatchedSkus, useLocalWatchlist, watchedSkus, recent, recentOnly]);

  // 仅在选中行离开视口时移动列表，不滚动整个页面。
  function revealSelected() {
    const list = skuList.current;
    const row = list?.querySelector(".sku-item-row.active");
    if (!list || !row) return;
    const box = (compact ? picker.current : list)?.getBoundingClientRect();
    const rect = row.getBoundingClientRect();
    if (box && (rect.top < box.top || rect.bottom > box.bottom)) row.scrollIntoView({block: "nearest"});
  }
  useEffect(() => {
    if (!compact && !collapsed) revealSelected();
  }, [selectedSku, visibleSkus, isSkuListReady, collapsed, compact]);

  const chartPalette = useMemo(() => getChartThemePalette(theme), [theme]);

  const chartOption: RadarChartOption = useMemo(() => {
    if (!activeTrend) return {};
    const metricLabel = metric === "net_premium" ? "净溢价 (¥)" : "一口总价 (¥)";
    // 提示框与图例共用求购名称，避免改文案后把已收误标为已出。
    const bidLabel = "求购";
    const formatAxisDate = createAxisDateFormatter(activeTrend.timezone);
    const pal = chartPalette;

    return {
      backgroundColor: "transparent",
      tooltip: {
        confine: true,
        extraCssText: "max-width:min(300px,65vw);white-space:normal;overflow-wrap:anywhere;",
        trigger: "item",
        backgroundColor: pal.tooltipBg,
        borderColor: pal.tooltipBorder,
        textStyle: { color: pal.tooltipText, fontSize: 12 },
        formatter: (params: unknown) => {
          const p = params as {
            seriesName: string;
            seriesType: string;
            data: {
              value: [string | number, number];
              raw?: {
                title: string;
                creator: string;
                link?: string;
                trade_status?: "active" | "closed";
                price_mode: string;
                expire_date: string | null;
                net_premium_cny: number | null;
                ask_price_cny: number | null;
                transfer_type: string;
              };
              low?: number; high?: number;
              count?: number;
              dateLabel?: string;
            };
          };
          if (p.seriesType === "line") {
            const [d, v] = p.data.value;
            const dateText =
              p.data.dateLabel ||
              (typeof d === "number" && Number.isFinite(d)
                ? new Date(d).toISOString().slice(0, 10)
                : String(d).slice(0, 10));
            return [
              `<div style="font-weight:600;margin-bottom:4px">${escapeHtml(p.seriesName)}</div>`,
              `日期：${escapeHtml(dateText)}<br/>`,
              p.data.low != null ? `报价范围：${formatCny(p.data.low)} ～ ${formatCny(p.data.high ?? null)}<br/>` : "",
              `日中位数：<b style="color:${pal.accentCyan}">${formatCny(v)}</b>（${escapeHtml(p.data.count ?? 0)} 条）`,
            ].join("");
          }
          const raw = p.data.raw;
          if (!raw) return "";
          const transferSuffix = raw.transfer_type ? ` · ${escapeHtml(raw.transfer_type)}` : "";
          const isClosed = raw.trade_status === "closed";
          const isBidSeries = p.seriesName === bidLabel;
          const statusLine = isClosed
            ? `状态：<span style="color:${pal.accentAmber};font-weight:600">${isBidSeries ? "已收（完结）" : "已出（完结）"}</span><br/>`
            : "";
          const clickHint = safeHttpUrl(raw.link)
            ? `<div style="margin-top:5px;font-size:11px;color:${pal.tooltipMuted}">点击查看原帖 ↗</div>`
            : "";
          return [
            `<div style="font-weight:600;max-width:300px;white-space:normal;margin-bottom:6px">${escapeHtml(raw.title)}</div>`,
            `方向：<b>${escapeHtml(p.seriesName)}</b><br/>`,
            statusLine,
            `作者：<span style="color:${pal.accentCyan}">${escapeHtml(raw.creator)}</span><br/>`,
            `价格类型：${escapeHtml(priceModeLabel(raw.price_mode))}<br/>`,
            `净溢价：<b>${escapeHtml(formatCny(raw.net_premium_cny, true))}</b> · 一口价：${escapeHtml(formatCny(raw.ask_price_cny))}<br/>`,
            `到期日：${escapeHtml(raw.expire_date || "未注明")}${transferSuffix}`,
            clickHint,
          ].join("");
        },
      },
      legend: {
        selectedMode: "multiple",
        type: "scroll",
        itemWidth: 14,
        itemHeight: 9,
        top: 0,
        // 手机上缩短图例，浮层仍使用完整系列名。
        formatter: (name: string) => compact ? name.replace("日中位数", "中位") : name,
        itemGap: compact ? 6 : 10,
        textStyle: { color: pal.legendText, fontSize: compact ? 11 : 12 },
      },
      grid: { left: 8, right: 18, containLabel: true, top: 58, bottom: compact ? 54 : 42 },
      dataZoom: [
        {
          type: "inside",
          xAxisIndex: 0,
          filterMode: "none",
        },
        {
          type: "slider",
          xAxisIndex: 0,
          filterMode: "none",
          height: compact ? 28 : 18,
          bottom: 8,
          borderColor: pal.zoomBorder,
          backgroundColor: pal.zoomBg,
          fillerColor: pal.zoomFiller,
          dataBackground: {
            lineStyle: { color: pal.zoomAccent, opacity: 0.35 },
            areaStyle: { color: pal.zoomAccent, opacity: 0.12 },
          },
          handleStyle: { color: pal.zoomAccent, borderColor: pal.zoomAccent },
          textStyle: { color: pal.axisLabel, fontSize: 10 },
        },
      ],
      xAxis: {
        type: "time",
        axisLine: { lineStyle: { color: pal.axisLine } },
        axisLabel: {
          color: pal.axisLabel,
          fontSize: 11,
          formatter: (val: number) => formatAxisDate(val),
        },
        splitLine: { show: false },
      },
      yAxis: {
        type: "value",
        name: metricLabel,
        nameTextStyle: { color: pal.axisLabel, fontSize: 11 },
        axisLabel: { color: pal.axisLabel, fontSize: 11, formatter: (value: number) => formatCny(value) },
        splitLine: { lineStyle: { color: pal.splitLine, type: "dashed" } },
      },
      series: [
        {
          name: "挂单",
          type: "scatter",
          symbolSize: 10,
          itemStyle: { color: pal.askPointFill, borderColor: pal.askPointBorder, borderWidth: 1 },
          data: activeTrend.ask_points
            .map((pt) => ({
              value: [parseIsoToMs(pt.timestamp), pt.value] as [number, number],
              raw: pt,
            }))
            .filter((item) => Number.isFinite(item.value[0])),
        },
        {
          name: bidLabel,
          type: "scatter",
          symbol: "diamond",
          symbolSize: 10,
          itemStyle: { color: pal.bidPointFill, borderColor: pal.bidPointBorder, borderWidth: 1 },
          data: activeTrend.bid_points
            .map((pt) => ({
              value: [parseIsoToMs(pt.timestamp), pt.value] as [number, number],
              raw: pt,
            }))
            .filter((item) => Number.isFinite(item.value[0])),
        },
        {
          name: "挂单日中位数",
          type: "line",
          smooth: false,
          symbol: "circle",
          symbolSize: 6,
          lineStyle: { color: pal.askLine, width: 2.2 },
          itemStyle: { color: pal.askLine },
          markLine: activeTrend.sku.ask_median == null ? undefined : {
            silent: true, symbol: "none", lineStyle: { type: "dashed", color: pal.legendText },
            // 窄屏将参考线说明移到图外，避免覆盖高低点和报价。
            label: { show: !compact, position: "insideEndTop", formatter: "挂单中位 " + formatCny(activeTrend.sku.ask_median) },
            data: [{ yAxis: activeTrend.sku.ask_median }],
          },
          markPoint: activeTrend.ask_daily_median.length < 2 ? undefined : {
            symbol: "circle", symbolSize: 9, silent: true,
            data: [
              { type: "max", label: { position: "top", formatter: "高 {c}", color: pal.askLine } },
              { type: "min", label: { position: "bottom", formatter: "低 {c}", color: pal.askLine } },
            ],
          },
          data: activeTrend.ask_daily_median
            .map((d) => ({
              value: [parseIsoToMs(d.midday_iso || `${d.date}T12:00:00+08:00`), d.median] as [number, number],
              dateLabel: d.date, ...activeTrend.daily_ranges?.ask[d.date],
              count: d.count,
            }))
            .filter((item) => Number.isFinite(item.value[0])),
        },
        {
          name: "求购日中位数",
          type: "line",
          smooth: false,
          symbol: "diamond",
          symbolSize: 6,
          lineStyle: { color: pal.bidLine, width: 2.2, type: "dashed" },
          itemStyle: { color: pal.bidLine },
          data: activeTrend.bid_daily_median
            .map((d) => ({
              value: [parseIsoToMs(d.midday_iso || `${d.date}T12:00:00+08:00`), d.median] as [number, number],
              dateLabel: d.date, ...activeTrend.daily_ranges?.bid[d.date],
              count: d.count,
            }))
            .filter((item) => Number.isFinite(item.value[0])),
        },
      ],
    };
  }, [activeTrend, metric, chartPalette, compact]);

  const compareChartOption: RadarChartOption = useMemo(() => {
    if (!activeCompare) return {};
    const metricLabel = metric === "net_premium" ? "净溢价 (¥)" : "一口总价 (¥)";
    const formatAxisDate = createAxisDateFormatter(activeCompare.timezone);
    const pal = chartPalette;

    const labelCounts = new Map<string, number>();
    for (const item of activeCompare.series) {
      labelCounts.set(item.sku_label, (labelCounts.get(item.sku_label) ?? 0) + 1);
    }

    const seriesList: Record<string, unknown>[] = [];
    activeCompare.series.forEach((item, idx) => {
      const color = pal.compareColors[idx % pal.compareColors.length];
      const displayLabel =
        (labelCounts.get(item.sku_label) ?? 0) > 1
          ? `${item.sku_label} [${item.sku_key}]`
          : item.sku_label;
      seriesList.push({
        name: `${displayLabel}（挂单）`,
        type: "line",
        smooth: false,
        symbol: "circle",
        symbolSize: 6,
        lineStyle: { color, width: 2.3 },
        itemStyle: { color },
        data: item.ask_daily_median
          .map((d) => ({
            value: [parseIsoToMs(d.midday_iso || `${d.date}T12:00:00+08:00`), d.median] as [
              number,
              number,
            ],
            dateLabel: d.date,
            count: d.count,
            skuLabel: displayLabel,
            sideLabel: "挂单",
          }))
          .filter((pt) => Number.isFinite(pt.value[0])),
      });
      if (item.bid_daily_median.length > 0) {
        seriesList.push({
          name: `${displayLabel}（求购）`,
          type: "line",
          smooth: false,
          symbol: "diamond",
          symbolSize: 5,
          lineStyle: { color, width: 1.6, type: "dashed", opacity: 0.78 },
          itemStyle: { color, opacity: 0.85 },
          data: item.bid_daily_median
            .map((d) => ({
              value: [parseIsoToMs(d.midday_iso || `${d.date}T12:00:00+08:00`), d.median] as [
                number,
                number,
              ],
              dateLabel: d.date,
              count: d.count,
              skuLabel: displayLabel,
              sideLabel: "求购",
            }))
            .filter((pt) => Number.isFinite(pt.value[0])),
        });
      }
    });

    return {
      backgroundColor: "transparent",
      tooltip: {
        confine: true,
        extraCssText: "max-width:min(300px,65vw);white-space:normal;overflow-wrap:anywhere;",
        trigger: "item",
        backgroundColor: pal.tooltipBg,
        borderColor: pal.tooltipBorder,
        textStyle: { color: pal.tooltipText, fontSize: 12 },
        formatter: (params: unknown) => {
          const p = params as {
            seriesName: string;
            data?: {
              value?: [number, number];
              dateLabel?: string;
              count?: number;
              skuLabel?: string;
              sideLabel?: string;
            };
          };
          const val = p.data?.value?.[1];
          const dateText = p.data?.dateLabel || "";
          const skuLabel = p.data?.skuLabel || p.seriesName;
          const sideLabel = p.data?.sideLabel || "";
          return [
            `<div style="font-weight:600;margin-bottom:4px">${escapeHtml(skuLabel)}</div>`,
            sideLabel ? `方向：${escapeHtml(sideLabel)}<br/>` : "",
            `日期：${escapeHtml(dateText)}<br/>`,
            `日中位数：<b style="color:${pal.accentCyan}">${formatCny(val)}</b>（${escapeHtml(p.data?.count ?? 0)} 条）`,
          ].join("");
        },
      },
      legend: {
        type: "scroll",
        itemWidth: 14,
        itemHeight: 9,
        top: 0,
        textStyle: { color: pal.legendText, fontSize: 11 },
      },
      grid: { left: 8, right: 18, containLabel: true, top: 58, bottom: compact ? 54 : 42 },
      dataZoom: [
        { type: "inside", xAxisIndex: 0, filterMode: "none" },
        {
          type: "slider",
          xAxisIndex: 0,
          filterMode: "none",
          height: compact ? 28 : 18,
          bottom: 8,
          borderColor: pal.zoomBorder,
          backgroundColor: pal.zoomBg,
          fillerColor: pal.zoomFiller,
          handleStyle: { color: pal.zoomAccent, borderColor: pal.zoomAccent },
          textStyle: { color: pal.axisLabel, fontSize: 10 },
        },
      ],
      xAxis: {
        type: "time",
        axisLine: { lineStyle: { color: pal.axisLine } },
        axisLabel: {
          color: pal.axisLabel,
          fontSize: 11,
          formatter: (val: number) => formatAxisDate(val),
        },
        splitLine: { show: false },
      },
      yAxis: {
        type: "value",
        name: metricLabel,
        nameTextStyle: { color: pal.axisLabel, fontSize: 11 },
        axisLabel: { color: pal.axisLabel, fontSize: 11, formatter: (value: number) => formatCny(value) },
        splitLine: { lineStyle: { color: pal.splitLine, type: "dashed" } },
      },
      series: seriesList,
    };
  }, [activeCompare, metric, chartPalette, compact]);

  // 仅在散点明细被截断时回查单日，不让旧响应覆盖新日期。
  const [dayData, setDayData] = useState<SkuTrendResponse | null>(null);
  const [dayError, setDayError] = useState(false);
  useEffect(() => {
    setDayData(null);
    setDayError(false);
    if (!recordDay || !activeTrend?.truncated) return;
    const c = new AbortController();
    api.getSkuTrend(activeTrend.sku.sku_key, mode, metric, days, c.signal, recordDay)
      .then(data => { if (!c.signal.aborted) setDayData(data); })
      .catch(() => { if (!c.signal.aborted) setDayError(true); });
    return () => c.abort();
  }, [recordDay, activeTrend, mode, metric, days]);

  const records = useMemo(() => {
    if (!recordDay) return activeTrend?.records ?? [];
    return ((activeTrend?.truncated ? dayData : activeTrend)?.records ?? [])
      .filter(r => r.local_day === recordDay);
  }, [activeTrend, dayData, recordDay]);
  const visibleRecords = useMemo(() =>
    filterTrades(records, direction, order, hideClosedRecords, metric),
    [records, direction, order, hideClosedRecords, metric]);
  const closedRecordsCount = records.filter(r => r.trade_status === "closed").length;

  const primaryVendors = vendors.filter((v) => v.priority === 1);
  const otherVendors = vendors.filter((v) => v.priority !== 1);

  const handleRecordEditSaved = useCallback(
    (res: AdminTradeRecordUpdateResponse, movedAway: boolean) => {
      setEditingTarget(null);
      if (movedAway) {
        if (res.record.asset_type === "non_vps") {
          onNotify("已标记为非 VPS 交易并移出当前机型走势，可在「已校准记录」中随时恢复。");
        } else if (res.record.sku_key === "unknown") {
          onNotify("已解除机型关联并移出当前机型走势，可在「已校准记录」中随时恢复。");
        } else {
          onNotify(`已改绑至「${res.record.sku_label}」，走势与统计已同步更新。`);
        }
      } else {
        onNotify("交易记录人工校准已保存，走势与中位数已同步刷新。");
      }
      setLocalRefreshTick((t) => t + 1);
      onDataChanged?.();
    },
    [onNotify, onDataChanged]
  );

  const handleRecordEditReset = useCallback(
    (res: AdminTradeRecordResetResponse, movedAway: boolean) => {
      setEditingTarget(null);
      if (res.deleted) {
        onNotify("已恢复自动解析：该帖按当前规则判定为非交易帖，已从交易记录移除。");
      } else if (movedAway && res.record) {
        onNotify(`已恢复自动解析，记录已归属至「${res.record.sku_label}」。`);
      } else {
        onNotify("已恢复自动解析并撤销人工锁定。");
      }
      setLocalRefreshTick((t) => t + 1);
      onDataChanged?.();
    },
    [onNotify, onDataChanged]
  );

  const handleManualModalReset = useCallback(
    (res: AdminTradeRecordResetResponse, _item: AdminTradeRecordDetail) => {
      if (res.deleted) {
        onNotify("已恢复自动解析：该帖按当前规则判定为非交易帖，已从交易记录移除。");
      } else if (res.record) {
        onNotify(`已恢复自动解析，记录当前归属至「${res.record.sku_label}」。`);
      } else {
        onNotify("已恢复自动解析并撤销人工锁定。");
      }
      setLocalRefreshTick((t) => t + 1);
      onDataChanged?.();
    },
    [onNotify, onDataChanged]
  );

  const handleEditFromManualModal = useCallback((item: AdminTradeRecordDetail) => {
    setEditingTarget({
      record: item,
      skuKey: item.sku_key,
      skuLabel: item.sku_label,
      vendor: item.vendor,
    });
  }, []);

  // 首日中位数为零或负值时，百分比容易误导，只显示金额变化。
  // 趋势窗口以机型最新记录为准，标出实际参与比较的两个报价日。
  const daily = activeTrend?.ask_daily_median ?? [];
  const firstMedian = daily[0]?.median;
  const change = activeTrend?.sku.delta_cny;
  const percent = firstMedian != null && firstMedian > 0 && change != null
    ? ((change / firstMedian) * 100).toFixed(1) + "%" : null;

  const market = activeTrend?.market;
  const quote = (value: number | null) => formatCny(value, metric === "net_premium");
  const [manualLink, setManualLink] = useState("");
  useEffect(() => setManualLink(""), [mode, selectedVendor, selectedSku, compareMode, compareSkus, metric, days]);
  async function shareTrend() {
    // 从白名单重建链接，不转发地址栏里的外部参数、哈希或身份信息。
    const link = new URL(window.location.pathname, window.location.origin);
    link.searchParams.set("tab", "trends");
    link.searchParams.set("vendor", selectedVendor);
    if (selectedSku) link.searchParams.set("sku", selectedSku);
    if (compareMode) link.searchParams.set("compare", compareSkus.join(","));
    link.searchParams.set("days", String(days));
    link.searchParams.set("market_metric", metric);
    link.searchParams.set("market_source", mode);
    try {
      await navigator.clipboard.writeText(link.href);
      onNotify("行情链接已复制");
    } catch { setManualLink(link.href); }
  }
  const shareButton = <button className="btn btn-sm" onClick={shareTrend}>复制行情链接</button>;
  const vendorRows = useMemo(() => [...skus].sort((a, b) =>
    (b.week_posts ?? 0) - (a.week_posts ?? 0) || b.total_count - a.total_count), [skus]);
  // 切换查看对象只重置右栏，保留机型列表的位置和刷新时的阅读进度。
  useEffect(() => {
    if (detailPane.current) detailPane.current.scrollTop = 0;
  }, [selectedSku, compareMode, selectedVendor]);

  const filters = <>
    <div className="segmented" title="切换图表时间区间">
      {TREND_DAYS_OPTIONS.map((opt) => (
        <button
          key={opt.value}
          className={days === opt.value ? "active" : ""}
          onClick={() => handleSelectDays(opt.value)}
        >
          {opt.label}
        </button>
      ))}
    </div>
    <div className="segmented">
      <button
        className={metric === "net_premium" ? "active" : ""}
        onClick={() => setMetric("net_premium")}
      >
        净溢价
      </button>
      <button
        className={metric === "ask_price" ? "active" : ""}
        onClick={() => setMetric("ask_price")}
      >
        一口价
      </button>
    </div>
  </>;
  const [targetSku, setTargetSku] = useState("");
  const [ceiling, setCeiling] = useState("");
  const [savingTarget, setSavingTarget] = useState(false);
  const watchButton = <>
    {isAdmin && mode !== "demo" && activeTrend && <button className="btn btn-sm"
      disabled={loadingTrend || !isTrendMatched} onClick={() => {
        setCeiling("");
        setTargetSku(targetSku === selectedSku ? "" : activeTrend.sku.sku_key);
      }}>到价推送</button>}
    {activeTrend && (
      <button
        className="btn btn-sm"
        onClick={() => void toggleWatchSku()}
        disabled={watchBusy || loadingTrend || !isTrendMatched || !canToggleCurrentWatch}
        title={
          !canToggleCurrentWatch
            ? isCurrentWatched
              ? "暂时无法取消关注"
              : "暂时无法添加关注"
            : undefined
        }
      >
        <Star
          size={13}
          fill={isCurrentWatched ? "var(--accent-amber)" : "none"}
          color={isCurrentWatched ? "var(--accent-amber)" : "currentColor"}
        />
        {isCurrentWatched ? "已关注机型" : "关注机型"}
      </button>
    )}
  </>;
  const selector = (
    <div className="panel">
        <div className="panel-title" style={{ marginBottom: 10 }}>
          <TrendingUp size={15} color="var(--accent-cyan)" />
          商家与机型
          <button className="btn btn-sm recent-toggle" aria-pressed={recentOnly}
            onClick={() => setRecentOnly(!recentOnly)}>{recentOnly ? "全部机型" : "最近浏览"}</button>
          {compact && <button className="btn picker-close" aria-label="关闭" onClick={() => picker.current?.close()}><X size={18} /></button>}
        </div>

        <div className="vendor-pills">
          <button
            className={`pill-btn ${selectedVendor === "ALL" ? "active" : ""}`}
            onClick={() => handleSelectVendor("ALL")}
          >
            全部
          </button>
          {primaryVendors.map((v) => (
            <button
              key={v.name}
              className={`pill-btn ${selectedVendor === v.name ? "active" : ""}`}
              onClick={() => handleSelectVendor(v.name)}
            >
              {v.name}
            </button>
          ))}
          {otherVendors.map((v) => (
            <button
              key={v.name}
              className={`pill-btn ${selectedVendor === v.name ? "active" : ""}`}
              onClick={() => handleSelectVendor(v.name)}
            >
              {v.name}
            </button>
          ))}
        </div>

        <div className="sku-filter-bar">
          <div className="admin-search-input-wrap">
            <Search size={13} className="admin-search-icon" />
            <input
              type="text"
              className="text-input admin-search-input"
              placeholder="搜机型 / 商家 / 地区..."
              value={skuSearch}
              onChange={(e) => setSkuSearch(e.target.value)}
            />
          </div>
          <div className="sku-filter-controls">
            <select
              className="select-input sku-sort-select"
              value={skuSort}
              onChange={(e) => setSkuSort(e.target.value as SkuSortKey)}
              aria-label="机型排序方式"
            >
              <option value="count">按热度排序</option>
              <option value="latest">按最新挂单</option>
              <option value="premium_desc">溢价高 → 低</option>
              <option value="premium_asc">溢价低 → 高</option>
            </select>
            <button
              type="button"
              className={`pill-btn sku-watch-pill ${onlyWatchedSkus ? "active" : ""}`}
              onClick={() => setOnlyWatchedSkus((prev) => !prev)}
            >
              <Star
                size={11}
                fill={onlyWatchedSkus ? "var(--accent-amber)" : "none"}
                color={onlyWatchedSkus ? "var(--accent-amber)" : "currentColor"}
              />
              仅看关注
            </button>
          </div>
        </div>

        {compareSkus.length > 0 && (
          <div className="compare-bar">
            <span className="mono" style={{ fontSize: 12 }}>
              对比池：{compareSkus.length} / 4
            </span>
            <div className="tag-row">
              <button
                type="button"
                className={`btn btn-sm ${compareMode ? "btn-primary" : ""}`}
                disabled={compareSkus.length < 2}
                onClick={handleEnterCompare}
              >
                <GitCompare size={12} />
                {compareMode ? "正在对比" : "开始对比"}
              </button>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={handleClearCompare}
                title="清空对比列表"
              >
                <X size={12} />
                清空
              </button>
            </div>
          </div>
        )}

        {!isSkuListReady ? (
          <div className="empty-state">
            {skusError ? `机型列表加载失败：${skusError}` : "正在加载机型列表..."}
          </div>
        ) : skus.length === 0 ? (
          <EmptyState>暂无相关行情</EmptyState>
        ) : visibleSkus.length === 0 ? (
          <div className="empty-state">
            <div>未找到匹配机型</div>
            <button
              type="button"
              className="btn btn-sm"
              style={{ marginTop: 10 }}
              onClick={() => {
                setSkuSearch("");
                setOnlyWatchedSkus(false);
                setRecentOnly(false);
              }}
            >
              重置筛选
            </button>
          </div>
        ) : (
          <div ref={skuList} className="sku-list">
            {visibleSkus.map((sku) => {
              const skuWatched = useLocalWatchlist
                ? watchedSkus.has(sku.sku_key)
                : Boolean(sku.is_watched);
              const inCompare = compareSkus.includes(sku.sku_key);
              const isSelected = !compareMode && selectedSku === sku.sku_key;
              return (
                <div
                  key={sku.sku_key}
                  className={`sku-item-row ${isSelected ? "active" : ""} ${inCompare ? "in-compare" : ""}`}
                >
                  <button
                    type="button"
                    className="sku-item-main"
                    onClick={() => handleSelectSku(sku.sku_key)}
                    disabled={!isSkuListReady}
                  >
                    <div className="sku-item-top">
                      <span className="sku-item-name">
                        {skuWatched && <Star size={11} fill="var(--accent-amber)" color="var(--accent-amber)" />}
                        {sku.sku_label}
                      </span>
                      <span className="mono" style={{ color: "var(--accent-cyan)", fontSize: 12 }}>
                        {formatCny(sku.median_ask_premium_cny, true)}
                        {!!sku.ask_change_cny && <span title={"最近两次挂单变化 " + formatCny(sku.ask_change_cny, true)}
                          className={sku.ask_change_cny > 0 ? "status-text-danger" : "status-text-ok"}>
                          {sku.ask_change_cny > 0 ? " ↑" : " ↓"}
                        </span>}
                      </span>
                    </div>
                    <div className="sku-item-bottom">
                      <span>
                        {sku.vendor} {sku.region ? `· ${sku.region}` : ""}
                      </span>
                      <span className="mono">
                        出 {sku.ask_count} / 收 {sku.bid_count}
                      </span>
                    </div>
                  </button>
                  <button
                    type="button"
                    className={`sku-compare-toggle ${inCompare ? "active" : ""}`}
                    onClick={() => handleToggleCompareSku(sku.sku_key)}
                    title={inCompare ? "移出同屏对比" : "加入同屏对比（最多 4 款）"}
                    aria-label={inCompare ? `移出对比 ${sku.sku_label}` : `加入对比 ${sku.sku_label}`}
                  >
                    {inCompare ? <Check size={12} /> : <Plus size={12} />}
                  </button>
                </div>
              );
            })}
          </div>
        )}
    </div>
  );

  return (
    <div className={collapsed && !compact ? "trend-layout is-wide" : "trend-layout"}>
      {compact ? (
        <>
          <button className="btn picker-open" onClick={() => { picker.current?.showModal(); revealSelected(); }}>
            <Search size={16} /> 切换机型 / 对比
            <span>{compareMode ? `对比 ${compareSkus.length} 款` : selectedVendor === "ALL" ? "全部商家" : selectedVendor}</span>
          </button>
          <dialog ref={picker} className="trend-picker" aria-label="商家与机型">{selector}</dialog>
        </>
      ) : selector}

      {/* 右侧趋势图 + 原始交易表（或同屏多 SKU 对比视图） */}
      <div ref={detailPane} className="trend-detail" role="region" aria-label="行情与交易记录" tabIndex={compact ? undefined : 0}>
        <div className="trend-tools">
          <div className="trend-tools-title">
            {!compact && <button className="btn btn-sm" aria-expanded={!collapsed}
              onClick={() => setCollapsed(!collapsed)}>{collapsed ? "展开机型" : "收起机型"}</button>}
            <strong>{compareMode ? "机型对比" : activeTrend?.sku.sku_label || "价格趋势"}</strong>
            {!compareMode && activeTrend && <>
              <span>{activeTrend.sku.region}</span>
              <span>最新挂单 <b>{quote(activeTrend.sku.latest_ask)}</b></span>
            </>}
          </div>
          <div className="filter-row">
            {filters}
            {!compareMode && watchButton}
            {isAdmin && mode !== "demo" && !compareMode && targetSku && activeTrend?.sku.sku_key === targetSku &&
              <form className="target-editor" onSubmit={async e => {
                e.preventDefault();
                if (savingTarget || !ceiling.trim()) return;
                setSavingTarget(true);
                try {
                  await api.setPriceTarget(targetSku, Number(ceiling));
                  setTargetSku("");
                  onNotify("已保存到价推送 · " + targetSku);
                } catch (err) {
                  onNotify(err instanceof Error ? err.message : "保存失败", true);
                } finally { setSavingTarget(false); }
              }}>
                <label>{activeTrend.sku.sku_label} · 净溢价不高于
                  <input className="text-input" type="number" step="0.01" required placeholder="金额（元）"
                    value={ceiling} onChange={e => setCeiling(e.target.value)} />
                </label>
                <button className="btn btn-sm" disabled={savingTarget}>保存推送</button>
                <button className="btn btn-sm" type="button" onClick={() => setTargetSku("")}>取消</button>
                <small>更新此机型的快捷订阅。仅真实卖单，采集命中后发至后台已启用的渠道。</small>
              </form>}
            {shareButton}
            <button className="btn btn-sm" disabled={compareMode ? !hasCompareChartData : !hasChartData}
              onClick={() => { setExpandedChart(true); fullscreen.current?.showModal(); }}>全屏图表</button>
          </div>
        </div>
        {manualLink && <input aria-label="手动复制行情链接" className="share-copy" readOnly
          value={manualLink} onFocus={e => e.target.select()} onClick={e => e.currentTarget.select()} />}
        {!compareMode && isSkuListReady && selectedVendor !== "ALL" && vendorRows.length > 0 && (
          <details className="panel vendor-overview" key={selectedVendor}>
            <summary>
              <strong>{selectedVendor} 商家行情</strong> · {vendorRows.length} 款 · 近 7 天 {vendorRows.reduce((n,s) => n + (s.week_posts ?? 0), 0)} 帖
            </summary>
            <div className="vendor-line"><span>机型 / 地区</span><span>周热度</span><span>在售净溢价</span></div>
            {vendorRows.map(s => <button key={s.sku_key} className="vendor-line"
              aria-pressed={s.sku_key === selectedSku} onClick={e => {
                handleSelectSku(s.sku_key);
                const panel = e.currentTarget.closest("details");
                if (panel) panel.open = false;
              }}>
              <span>{s.sku_label}<small>{s.region}</small></span>
              <span>{s.week_posts ?? 0} 帖</span>
              <span>{formatCny(s.active_low, true)}</span>
            </button>)}
            <small>在售净溢价取近 30 天未完结挂单最低值</small>
          </details>
        )}
        {compareMode ? (
          <>
            <div className="panel">
              <div className="panel-header">
                <div>
                  <div className="panel-title">
                    <GitCompare size={16} color="var(--accent-cyan)" />
                    机型走势对比
                    <span className="badge badge-info mono">{compareSkus.length} 款机型</span>
                  </div>
                  <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 2 }}>
                    实线为挂单日中位数，虚线为求购日中位数。
                  </div>
                </div>

                <div className="filter-row">
                  <button type="button" className="btn btn-sm" onClick={handleClearCompare}>
                    <X size={13} />
                    退出对比
                  </button>
                </div>
              </div>

              {loadingCompare ? (
                <LoadingRows label="加载多机型对比趋势中" />
              ) : compareError ? (
                <div className="empty-state">对比趋势加载失败：{compareError}</div>
              ) : !hasCompareChartData ? (
                <div className="empty-state">暂无走势数据，试试其他时间范围或价格类型。</div>
              ) : (
                <EChartBox option={compareChartOption} height={380} />
              )}
            </div>

            <div className="panel">
              <div className="panel-header">
                <div className="panel-title">机型对比</div>
                <span style={{ fontSize: 12, color: "var(--text-muted)" }}>
                  点击机型查看交易明细
                </span>
              </div>

              {loadingCompare ? (
                <LoadingRows label="加载汇总指标中" />
              ) : !activeCompare || activeCompare.series.length === 0 ? (
                <EmptyState>暂无对比数据</EmptyState>
              ) : (
                <div className="table-wrap">
                  <table className="data-table compare-cards">
                    <thead>
                      <tr>
                        <th>机型</th>
                        <th>商家 / 地区</th>
                        <th>原帖配置</th>
                        <th>挂单日中位区间</th>
                        <th>期间记录数</th>
                        <th>挂单中位数</th>
                        <th>求购中位数</th>
                        <th>最新挂单</th>
                        <th>区间变化</th>
                        <th>卖盘基准中位数</th>
                        <th>操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {activeCompare.series.map((s, idx) => (
                        <tr key={s.sku_key}>
                          <td>
                            <button
                              type="button"
                              className="link-btn"
                              style={{ display: "inline-flex", alignItems: "center", gap: 6 }}
                              onClick={() => handleExitCompareToSku(s.sku_key, s.vendor)}
                            >
                              <span
                                style={{
                                  width: 9,
                                  height: 9,
                                  borderRadius: "50%",
                                  background: chartPalette.compareColors[idx % chartPalette.compareColors.length],
                                  display: "inline-block",
                                }}
                              />
                              {s.sku_label}
                            </button>
                          </td>
                          <td style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                            {s.vendor}
                            {s.region ? ` · ${s.region}` : ""}
                          </td>
                          <td data-label="原帖配置">
                            {s.spec && safeHttpUrl(s.spec.link)
                              ? <a href={safeHttpUrl(s.spec.link)!} target="_blank" rel="noopener noreferrer">{s.spec.text}</a>
                              : s.spec?.text || "未标注"}
                          </td>
                          <td data-label="挂单日中位区间" className="mono">
                            {s.ask_daily_median.length >= 2
                              ? quote(Math.min(...s.ask_daily_median.map(d => d.median))) + " ～ " + quote(Math.max(...s.ask_daily_median.map(d => d.median)))
                              : "不足两天"}
                          </td>
                          <td data-label="期间记录数" className="mono">
                            {s.total_count}（出 {s.ask_count} / 收 {s.bid_count}）
                          </td>
                          <td data-label="挂单中位数" className="mono" style={{ color: "var(--status-ask-text)", fontWeight: 600 }}>
                            {formatCny(s.ask_median, metric === "net_premium")}
                          </td>
                          <td data-label="求购中位数" className="mono" style={{ color: "var(--status-bid-text)" }}>
                            {formatCny(s.bid_median, metric === "net_premium")}
                          </td>
                          <td data-label="最新挂单" className="mono">
                            {formatCny(s.latest_ask, metric === "net_premium")}
                          </td>
                          <td data-label="中位数变化"
                            className="mono"
                            style={{
                              color:
                                (s.delta_cny ?? 0) > 0
                                  ? "var(--status-danger-text)"
                                  : (s.delta_cny ?? 0) < 0
                                    ? "var(--status-ok-text)"
                                    : undefined,
                            }}
                          >
                            {formatCny(s.delta_cny, true)}
                          </td>
                          <td data-label="挂单基准中位数" className="mono" style={{ color: "var(--accent-cyan)" }}>
                            <div>{formatCny(s.baseline_median_cny, metric === "net_premium")}</div>
                            <div style={{ fontSize: 11, color: "var(--text-muted)" }}>
                              {s.baseline_fallback === "ineligible"
                                ? "非标准机型"
                                : s.baseline_window_days && s.baseline_window_days > 0
                                  ? `${s.baseline_window_days}D${s.baseline_fallback ? `(${s.baseline_fallback})` : ""}`
                                  : s.baseline_fallback === "all"
                                    ? "全部历史"
                                    : s.baseline_sample_count > 0
                                      ? "全历史"
                                      : "暂无样本"}
                            </div>
                          </td>
                          <td>
                            <div className="tag-row" style={{ flexWrap: "nowrap" }}>
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                onClick={() => handleExitCompareToSku(s.sku_key, s.vendor)}
                              >
                                看单机
                              </button>
                              <button
                                type="button"
                                className="btn btn-sm btn-ghost"
                                onClick={() => handleToggleCompareSku(s.sku_key)}
                              >
                                移除
                              </button>
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </>
        ) : (
          <>
        <div className="panel">
          <div className="panel-header">
            <div>
              <div className="panel-title">
                {activeTrend && (activeTrend.sku.baseline_sample_count ?? 0) > 0 && (
                  <span className="badge badge-info mono">
                    {activeTrend.sku.baseline_window_days && activeTrend.sku.baseline_window_days > 0
                      ? `${activeTrend.sku.baseline_window_days}D 基准`
                      : "全历史基准"}{" "}
                    · {activeTrend.sku.baseline_sample_count} 样本
                  </span>
                )}
                {activeTrend?.sku.baseline_fallback === "90d" && (
                  <span className="badge badge-medium">样本不足，改用近 90 天</span>
                )}
                {activeTrend?.sku.baseline_fallback === "all" && (
                  <span className="badge badge-neutral">样本不足，改用全部历史</span>
                )}
                {activeTrend?.sku.baseline_fallback === "ineligible" && (
                  <span className="badge badge-neutral">非标准机型 · 不参与预警基准</span>
                )}
                {activeTrend && (activeTrend.sku.outliers_removed ?? 0) > 0 && (
                  <span className="badge badge-medium mono">
                    剔除 {activeTrend.sku.outliers_removed} 异常
                  </span>
                )}
              </div>
              <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 2 }}>
                红色为挂单，绿色为求购。点图例切换显示，点日线看当天记录，点报价看原帖。
              </div>
            </div>


          </div>

          {activeTrend && (
            <div className="stat-strip price-strip">
              {([
                ["最新挂单", activeTrend.sku.latest_ask, "ask"],
                ["最新求购", activeTrend.sku.latest_bid, "bid"],
                ["挂单中位数", activeTrend.sku.ask_median, ""],
                ["求购中位数", activeTrend.sku.bid_median, ""],
                ["挂单最低", activeTrend.sku.ask_low, ""],
                ["挂单最高", activeTrend.sku.ask_high, ""],
              ] as const).map(([label, value, side]) => (
                <div className={`stat-mini ${side}`} key={label}>
                  <div className="stat-mini-label">{label}</div>
                  <div className="stat-mini-value mono">{formatCny(value ?? null, metric === "net_premium")}</div>
                </div>
              ))}
              <div className="price-change">
                <span>
                  挂单日中位数变化
                  {daily.length >= 2 && (
                    <span style={{ display: "block", fontSize: 12 }}>
                      {daily[0].date} 至 {daily[daily.length - 1].date}
                    </span>
                  )}
                </span>
                <strong className="mono" style={{ color: (change ?? 0) > 0 ? "var(--status-ask-text)" : (change ?? 0) < 0 ? "var(--status-bid-text)" : undefined }}>
                  {formatCny(change ?? null, true)}{percent && `（${percent}）`}
                </strong>
              </div>
            </div>
          )}

          {market && (
            <section className="quote-panel">
              <div className="quote-head">
                <strong>近 30 天 · {metric === "net_premium" ? "净溢价" : "一口价"}</strong>
                <span>{market.count} 条挂单 · {market.count < 5 ? "样本不足" : market.count < 20 ? "样本有限" : "样本较多"}</span>
              </div>
              <div className="quote-grid">
                <span>最低在售 · {market.asks} 条<b>{quote(market.ask)}</b></span>
                <span>最高求购 · {market.bids} 条<b>{quote(market.bid)}</b></span>
                <span>买卖价差<b>{market.ask != null && market.bid != null ? formatCny(market.ask - market.bid) : "—"}</b></span>
              </div>
              {!!market.history_count && <div className="history-band">
                <span>历史最低 <b>{quote(market.history_low ?? null)}</b></span>
                <span>历史最高 <b>{quote(market.history_high ?? null)}</b></span>
                <span>{market.history_rank == null ? "历史挂单 " + market.history_count + " 条" :
                  "最低在售 · 历史第 " + market.history_rank + " 百分位"}</span>
              </div>}
              {market.count > 0 && <div>
                挂单中位 {quote(market.median)} · 区间 {quote(market.low)} ～ {quote(market.high)}
                {market.rank != null && market.count >= 5 && market.ask != null && market.median != null && (
                  <div className="quote-rank">
                    最低在售{market.ask === market.median ? "等于" : market.ask < market.median ? "低于" : "高于"}中位数 · 第 {market.rank} 百分位
                    <meter min="0" max="100" value={market.rank} aria-label="最低在售价格分位" />
                  </div>
                )}
              </div>}
            </section>
          )}
          {loadingTrend ? (
            <LoadingRows label="加载行情趋势中" />
          ) : trendError ? (
            <div className="empty-state">行情趋势加载失败：{trendError}</div>
          ) : !hasChartData ? (
            <div className="empty-state">
              暂无报价，试试切换价格类型。
            </div>
          ) : (
            <>
              {compact && activeTrend?.sku.ask_median != null && (
                <div className="price-change">虚线 · 区间挂单中位数 {quote(activeTrend.sku.ask_median)}</div>
              )}
              <EChartBox option={chartOption} height={360} onPointClick={handleChartPointClick} />
            </>
          )}
        </div>

        {/* 日线按站点日期筛选，避免浏览器时区导致跨日。 */}
        <div className="panel" id="daily-records">
          {recordDay && <button className="btn btn-sm" onClick={() => setRecordDay("")}>{recordDay} · 查看全部日期 ×</button>}
          <div className="panel-header">
            <div className="panel-title">
              交易记录
              <span className="badge badge-neutral mono">
                {visibleRecords.length}
                {visibleRecords.length !== records.length
                  ? ` / ${records.length}`
                  : ""}{" "}
                条
              </span>
              {closedRecordsCount > 0 && (
                <span className="badge badge-closed mono">已完结 {closedRecordsCount} 条</span>
              )}
            </div>
            <div className="filter-row">
              <select className="select-input" aria-label="交易方向" value={direction} onChange={e => setDirection(e.target.value)}>
                <option value="all">全部交易</option><option value="sell">仅在售</option><option value="buy">仅求购</option>
              </select>
              <select className="select-input" aria-label="交易排序" value={order} onChange={e => setOrder(e.target.value)}>
                <option value="latest">最新发布</option><option value="oldest">最早发布</option>
                <option value="asc">{metric === "ask_price" ? "一口价" : "净溢价"}从低到高</option>
                <option value="desc">{metric === "ask_price" ? "一口价" : "净溢价"}从高到低</option>
              </select>
              <label className="admin-checkbox-line" style={{ margin: 0 }}>
                <input
                  type="checkbox"
                  checked={hideClosedRecords}
                  onChange={(e) => setHideClosedRecords(e.target.checked)}
                />
                <span>隐藏已完结</span>
              </label>
              {isAdmin && (
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => setShowManualModal(true)}
                  title="查看并管理所有已人工校准的交易记录（含未归类与非 VPS 记录）"
                >
                  <ShieldCheck size={13} color="var(--accent-violet)" />
                  已校准记录
                </button>
              )}
            </div>
          </div>

          {recordDay && dayData?.truncated && <p>当天仅展示最新 2000 条记录</p>}
          {!recordDay && activeTrend?.truncated && (
            <div className="admin-inline-info" style={{ marginBottom: 12 }}>
              日线已覆盖当前时段全部{" "}
              <strong className="mono">
                {activeTrend.total_records_in_window ?? activeTrend.sku.total_count}
              </strong>{" "}
              条记录，散点与下方明细展示最新{" "}
              <strong className="mono">
                {activeTrend.returned_records ?? activeTrend.records.length}
              </strong>{" "}
              条。
            </div>
          )}

          {dayError ? <p>当天记录加载失败，请重新选择日期</p> : loadingTrend || (recordDay && activeTrend?.truncated && !dayData) ? (
            <LoadingRows label="加载交易记录中" />
          ) : !activeTrend || visibleRecords.length === 0 ? (
            <div className="empty-state">
              {records.length ? <button className="btn" onClick={() => {
                setDirection("all"); setHideClosedRecords(false);
              }}>没有符合条件的交易，重置筛选</button> : "暂无记录"}
            </div>
          ) : (
            <TrendRecordsTable
              records={visibleRecords}
              skuKey={activeTrend.sku.sku_key}
              isAdmin={isAdmin}
              onNavigateUser={onNavigateUser}
              onOpenCalculator={onOpenCalculator}
              onEditRecord={(rec) =>
                setEditingTarget({
                  record: rec,
                  skuKey: activeTrend.sku.sku_key,
                  skuLabel: activeTrend.sku.sku_label,
                  vendor: activeTrend.sku.vendor,
                })
              }
            />
          )}
        </div>
          </>
        )}
      </div>

      <dialog ref={fullscreen} className="trend-fullscreen" aria-label="全屏趋势图" onClose={() => setExpandedChart(false)}>
        {expandedChart && <>
          <div className="quote-head">
            <strong>{compareMode ? "机型走势对比" : activeTrend?.sku.sku_label || "价格趋势"}</strong>
            <button className="btn" onClick={() => fullscreen.current?.close()}>退出全屏</button>
          </div>
          <div className="filter-row">{filters}</div>
          {(compareMode ? loadingCompare : loadingTrend) ? <LoadingRows label="加载走势中" />
            : (compareMode ? hasCompareChartData : hasChartData)
              ? <EChartBox height="100%" option={compareMode ? compareChartOption : chartOption}
                  onPointClick={compareMode ? undefined : handleChartPointClick} />
              : <EmptyState>{compareMode ? compareError || "暂无对比数据" : trendError || "暂无报价"}</EmptyState>}
        </>}
      </dialog>
      {!compact && <BackToTop pane={detailPane} />}
      {isAdmin && showManualModal && (
        <ManualTradeRecordsModal
          mode={mode}
          refreshTick={refreshKey + localRefreshTick}
          suspendEscape={editingTarget !== null}
          onClose={() => setShowManualModal(false)}
          onEditItem={handleEditFromManualModal}
          onRecordReset={handleManualModalReset}
        />
      )}

      {isAdmin && editingTarget && (
        <TradeRecordEditModal
          record={editingTarget.record}
          currentSkuKey={editingTarget.skuKey}
          currentSkuLabel={editingTarget.skuLabel}
          currentVendor={editingTarget.vendor}
          onClose={() => setEditingTarget(null)}
          onSaved={handleRecordEditSaved}
          onReset={handleRecordEditReset}
        />
      )}
    </div>
  );
}
