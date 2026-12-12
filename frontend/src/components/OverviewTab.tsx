import { LoadingRows, EmptyState } from "./PageFeedback";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertCircle,
  AlertTriangle,
  ArrowRight,
  Bell,
  Check,
  CheckCheck,
  Flame,
  Radar,
  RefreshCw,
  Server,
  ShieldAlert,
} from "lucide-react";
import { api, formatCny, formatShortDate, isAbortError } from "../api";
import { ALERT_TYPE_LABELS, SEVERITY_LABELS } from "../constants";
import { localPrefs } from "../storage";
import type { Deal, SkuSummary, AlertItem, AlertsReadCapability, DataMode, OverviewResponse, TrendDays } from "../types";
import { MarketCalendar } from "./MarketCalendar";
import { MarketInsights } from "./MarketInsights";
import { MarketDigestCard } from "./MarketDigestCard";

interface OverviewTabProps {
  mode: DataMode;
  publicMode: boolean;
  overview: OverviewResponse | null;
  overviewLoading?: boolean;
  overviewError?: string | null;
  onRetryOverview?: () => void;
  alertsReadCap?: AlertsReadCapability;
  showDigest?: boolean;
  localWatch: boolean;
  onOpenDeals?: () => void;
  onOpenWatch?: () => void;
  refreshKey: number;
  prefsVersion?: number;
  onNavigateSku: (vendor: string, skuKey?: string, days?: TrendDays) => void;
  onNavigateUser: (creator: string) => void;
  onAlertsChanged: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

const PAGE_SIZE = 10;

// 折叠状态仅保存布局偏好；收起后保留内部筛选及已加载的分页。
function HomeBlock({title, children}: {title:string; children:React.ReactNode}) {
  const key = "radar.home.fold." + title;
  const [folded, setFolded] = useState(() => {
    try { return localStorage.getItem(key) === "1"; } catch { return false; }
  });
  return <section className="home-block">
    <button className="home-fold" aria-expanded={!folded} onClick={() => {
      setFolded(!folded);
      try { localStorage.setItem(key, folded ? "0" : "1"); } catch { /* 本次仍可折叠 */ }
    }}>{title}<span>{folded ? "展开 ＋" : "收起 −"}</span></button>
    <div hidden={folded}>{children}</div>
  </section>;
}

function HomeFocus({mode, refreshKey, localWatch, onOpenDeals, onOpenWatch, onNavigateSku, onAlert}:
  Pick<OverviewTabProps,"mode"|"refreshKey"|"localWatch"|"onOpenDeals"|"onOpenWatch"|"onNavigateSku"> &
  {onAlert:(item:AlertItem)=>void}) {
  const [deals, setDeals] = useState<Deal[] | null>();
  const [watch, setWatch] = useState<SkuSummary[] | null>();
  const [alerts, setAlerts] = useState<AlertItem[] | null>();
  const showDeals = !!onOpenDeals, showWatch = !!onOpenWatch;
  useEffect(() => {
    const c = new AbortController();
    if (showDeals) api.getOffers(mode,c.signal).then(res => {
      if (!c.signal.aborted) setDeals(res.items.sort((a,b)=>b.timestamp-a.timestamp).slice(0,3));
    }).catch(() => { if (!c.signal.aborted) setDeals(null); });
    if (showWatch) api.getSkus(mode,"ALL",c.signal).then(res => {
      const keys = localWatch ? localPrefs.getWatchedSkus() : null;
      if (!c.signal.aborted) setWatch(res.items.filter(s => keys ? keys.has(s.sku_key) : s.is_watched)
        .sort((a,b)=>Date.parse(b.latest_pub_date)-Date.parse(a.latest_pub_date)).slice(0,3));
    }).catch(() => { if (!c.signal.aborted) setWatch(null); });
    api.getAlerts(mode,{severity:"high",limit:3},c.signal).then(res => {
      if (!c.signal.aborted) setAlerts(res.items);
    }).catch(() => { if (!c.signal.aborted) setAlerts(null); });
    return () => c.abort();
  },[mode,refreshKey,localWatch,showDeals,showWatch]);
  const empty = (data: unknown[] | null | undefined, text:string) => !data?.length &&
    <p>{data === undefined ? "加载中…" : data === null ? "暂时无法加载" : text}</p>;
  return <div className="home-focus">
    {onOpenDeals && <section className="panel">
      <button className="focus-heading" onClick={onOpenDeals}>最新捡漏 <ArrowRight size={15}/></button>
      {empty(deals,"暂无符合条件的挂单")}
      {deals?.map(d => <button className="focus-item" key={d.post_id} onClick={()=>onNavigateSku(d.vendor,d.sku_key)}>
        <span>{d.is_demo ? "演示 · " : ""}{d.sku_label}</span><b className="status-text-ok">低 {formatCny(d.gap)}</b>
      </button>)}
    </section>}
    {onOpenWatch && <section className="panel">
      <button className="focus-heading" onClick={onOpenWatch}>关注动态 <ArrowRight size={15}/></button>
      {empty(watch,"关注机型后，在这里查看近 7 天动态")}
      {watch?.map(s => <button key={s.sku_key} className="focus-item" onClick={()=>onNavigateSku(s.vendor,s.sku_key,7)}>
        <span>{s.sku_label}</span><b>7 天 {s.week_posts ?? 0} 帖</b>
      </button>)}
    </section>}
    <section className="panel">
      <div className="focus-heading">重要预警 <AlertTriangle size={15} color="var(--accent-amber)"/></div>
      {empty(alerts,"暂无高危预警")}
      {alerts?.map(a => <button key={a.id} className="focus-item" title={a.title} onClick={()=>onAlert(a)}>
        <span>{a.title}</span><b>{formatShortDate(a.created_at)}</b>
      </button>)}
    </section>
  </div>;
}

function getAlertKey(item: AlertItem): string {
  return item.alert_key || String(item.id);
}

export function OverviewTab({
  mode,
  publicMode,
  overview,
  overviewLoading = false,
  overviewError = null,
  onRetryOverview,
  alertsReadCap,
  showDigest = true, localWatch, onOpenDeals, onOpenWatch,
  refreshKey,
  prefsVersion = 0,
  onNavigateSku,
  onNavigateUser,
  onAlertsChanged,
  onNotify,
}: OverviewTabProps) {
  const effectiveAlertsCap: AlertsReadCapability = alertsReadCap ?? {
    use_server_storage: !publicMode,
    can_mark_read: !publicMode,
    can_mark_all_read: !publicMode,
  };
  const useLocalAlertRead = !effectiveAlertsCap.use_server_storage;

  const [rawAlerts, setRawAlerts] = useState<AlertItem[]>([]);
  const [loadedQueryKey, setLoadedQueryKey] = useState<string | null>(null);
  const [alertsError, setAlertsError] = useState<string | null>(null);
  const [readKeys, setReadKeys] = useState<Set<string>>(() => localPrefs.getReadAlerts());

  useEffect(() => {
    setReadKeys(localPrefs.getReadAlerts());
  }, [prefsVersion]);
  const [alertType, setAlertType] = useState("all");
  const [severity, setSeverity] = useState("all");
  const [readFilter, setReadFilter] = useState("all");
  const [loadingAlerts, setLoadingAlerts] = useState(false);

  const center = useRef<HTMLDivElement>(null);
  const [batchBusy, setBatchBusy] = useState(false);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const filterKey = `${mode}|${alertType}|${severity}|${readFilter}|${useLocalAlertRead}`;
  const currentQueryKey = `${filterKey}|${page}`;
  const isListReady = !loadingAlerts && !batchBusy && loadedQueryKey === currentQueryKey;
  const hasActiveFilter = alertType !== "all" || severity !== "all" || readFilter !== "all";
  const pageCount = Math.max(1, Math.ceil(total / PAGE_SIZE));

  useEffect(() => { setPage(1); }, [filterKey]);

  useEffect(() => {
    // 本机还没有任何已读记录时，无需扫描历史页。
    if (useLocalAlertRead && readFilter === "read" && readKeys.size === 0) {
      setRawAlerts([]);
      setLoadedQueryKey(currentQueryKey);
      setAlertsError(null);
      setLoadingAlerts(false);
      setTotal(0);
      return;
    }
    const controller = new AbortController();
    setLoadingAlerts(true);
    setAlertsError(null);
    const offset = (page - 1) * PAGE_SIZE;

    async function loadPage() {
      const filters = { alert_type: alertType, severity, is_read: useLocalAlertRead ? "all" : readFilter };
      // 公开模式的已读状态只在本机。按批查找足够填满本页的匹配项，不向服务器上传阅读记录。
      const localFilter = useLocalAlertRead && readFilter !== "all";
      const matches: AlertItem[] = [];
      let cursor = localFilter ? 0 : offset;
      let count = 0;
      do {
        const res = await api.getAlerts(mode, {
          ...filters, offset: cursor, limit: localFilter ? 100 : PAGE_SIZE,
        }, controller.signal);
        if (controller.signal.aborted) return;
        count = res.total ?? res.items.length;
        if (!localFilter) {
          matches.push(...res.items);
          break;
        }
        matches.push(...res.items.filter(item => readKeys.has(getAlertKey(item)) === (readFilter === "read")));
        cursor += res.items.length;
        if (!res.items.length || cursor >= count) break;
      } while (matches.length <= offset + PAGE_SIZE);

      // 本地筛选未扫描完时只提供下一页，不把未筛选总数当作匹配数。
      const size = localFilter ? matches.length : count;
      if (offset >= size && page > 1) {
        setPage(Math.max(1, Math.ceil(size / PAGE_SIZE)));
        return;
      }
      setTotal(size);
      setRawAlerts(localFilter ? matches.slice(offset, offset + PAGE_SIZE) : matches.slice(0, PAGE_SIZE));
      setLoadedQueryKey(currentQueryKey);
    }
    void loadPage()
      .catch((err) => {
        if (controller.signal.aborted || isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "加载预警列表失败";
        // 筛选请求失败时清空旧结果并失效 loadedQueryKey，杜绝拿旧列表冒充新筛选结果
        setRawAlerts([]);
        setLoadedQueryKey(null);
        setAlertsError(msg);
        onNotify(msg, true);
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoadingAlerts(false);
        }
      });

    return () => {
      controller.abort();
    };
  }, [mode, alertType, severity, readFilter, useLocalAlertRead, readKeys, page, currentQueryKey, refreshKey, onNotify]);

  const effectiveAlerts = useMemo(() => {
    if (loadedQueryKey !== currentQueryKey) return [];
    const mapped = rawAlerts.map((item) => ({
      ...item,
      is_read: useLocalAlertRead ? readKeys.has(getAlertKey(item)) : item.is_read,
    }));
    if (readFilter === "unread") return mapped.filter((a) => !a.is_read);
    if (readFilter === "read") return mapped.filter((a) => a.is_read);
    return mapped;
  }, [rawAlerts, loadedQueryKey, currentQueryKey, readKeys, useLocalAlertRead, readFilter]);

  // 本地已读模式顶部未读 KPI 统一基于 overview.alert_keys（全量有效预警集合，不受分页与筛选截断影响）
  const allPublicAlertKeys = useMemo(() => overview?.alert_keys ?? [], [overview?.alert_keys]);

  const localUnreadCount = useMemo(
    () => allPublicAlertKeys.filter((key) => !readKeys.has(key)).length,
    [allPublicAlertKeys, readKeys]
  );

  const goToPage = (next: number) => {
    setPage(next);
    center.current?.scrollIntoView({ block: "start" });
  };

  const handleMarkRead = useCallback(
    async (item: AlertItem) => {
      if (!isListReady) return;
      const nextRead = !item.is_read;
      if (useLocalAlertRead) {
        try {
          const updated = localPrefs.setAlertRead(getAlertKey(item), nextRead);
          setReadKeys(new Set(updated));
        } catch (err) {
          onNotify(err instanceof Error ? err.message : "保存预警已读状态失败，请检查浏览器存储权限", true);
        }
        return;
      }

      if (!effectiveAlertsCap.can_mark_read) {
        onNotify("暂时无法标为已读", true);
        return;
      }

      try {
        await api.markAlertRead(item.id, nextRead);
        setRawAlerts((prev) =>
          prev.map((a) => (a.id === item.id ? { ...a, is_read: nextRead } : a))
        );
        onAlertsChanged();
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "更新预警状态失败", true);
      }
    },
    [isListReady, useLocalAlertRead, effectiveAlertsCap.can_mark_read, onAlertsChanged, onNotify]
  );

  const isPublicTruncated = useLocalAlertRead && Boolean(overview?.alert_keys_truncated);

  const handleBatchRead = async (scope: "page" | "all") => {
    if (!isListReady || (scope === "all" && hasActiveFilter)) return;
    const unread = effectiveAlerts.filter(item => !item.is_read);
    if (useLocalAlertRead) {
      try {
        // 存储按最旧到最新排列，确保裁剪时保留近期记录。
        const keys = scope === "page" ? unread.map(getAlertKey) : [...allPublicAlertKeys];
        setReadKeys(localPrefs.markAlertsRead(keys.reverse()));
      } catch {
        onNotify("无法保存已读状态，请检查浏览器存储权限", true);
      }
      return;
    }

    if (!effectiveAlertsCap.can_mark_all_read || (scope === "page" && !effectiveAlertsCap.can_mark_read)) return;
    setBatchBusy(true);
    try {
      if (scope === "all") {
        await api.markAllAlertsRead(mode);
      } else {
        // 全读接口只识别数据模式。对本页固定 ID 逐条写入，避免排序变化或筛选导致越界。
        const results = await Promise.allSettled(unread.map(item => api.markAlertRead(item.id, true)));
        const failed = results.filter(result => result.status === "rejected").length;
        if (failed) onNotify(`${failed} 条预警未能标记，请重试`, true);
        else onNotify(`已将本页 ${unread.length} 条预警标为已读`);
      }
      onAlertsChanged();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "批量标记已读失败", true);
    } finally {
      setBatchBusy(false);
    }
  };

  const handleAlertClick = (item: AlertItem) => {
    if (item.alert_type === "price_spike" || item.alert_type === "bargain_drop") {
      if (item.sku_key) {
        onNavigateSku("ALL", item.sku_key);
        return;
      }
    }
    if (item.creator) {
      onNavigateUser(item.creator);
    } else if (item.sku_key) {
      onNavigateSku("ALL", item.sku_key);
    }
  };

  const stats = overview?.stats;
  const displayUnread = useLocalAlertRead ? localUnreadCount : stats?.unread_alerts ?? 0;
  const alertKeysTotal = overview?.alert_keys_total ?? allPublicAlertKeys.length;
  const unreadHasPlus =
    isPublicTruncated && displayUnread >= allPublicAlertKeys.length && displayUnread > 0;
  const readAllBlockedByCap = !useLocalAlertRead && !effectiveAlertsCap.can_mark_all_read;
  const markReadBlockedByCap = !useLocalAlertRead && !effectiveAlertsCap.can_mark_read;
  const pageReadDisabled = !isListReady || readAllBlockedByCap || markReadBlockedByCap ||
    effectiveAlerts.every(item => item.is_read);

  if (!overview) {
    if (overviewError) {
      return (
        <div className="boot-state-wrap">
          <div className="panel boot-state-card">
            <div className="boot-state-icon error">
              <AlertCircle size={24} />
            </div>
            <h2 className="boot-state-title">无法加载雷达总览数据</h2>
            <p className="boot-state-desc">{overviewError}</p>
            {onRetryOverview && (
              <button className="btn btn-primary" onClick={onRetryOverview}>
                <RefreshCw size={14} />
                重试加载
              </button>
            )}
          </div>
        </div>
      );
    }
    return <LoadingRows label={overviewLoading ? "正在加载行情" : "等待行情"} />;
  }

  return (
    <div>
      <HomeBlock title="今日关注">
        <HomeFocus key={mode + String(localWatch)} mode={mode} refreshKey={refreshKey} localWatch={localWatch}
          onOpenDeals={onOpenDeals} onOpenWatch={onOpenWatch} onNavigateSku={onNavigateSku} onAlert={handleAlertClick}/>
      </HomeBlock>
      <HomeBlock title="市场概览">
      <section className="market-board">
        {/* 扫描图仅是品牌插画，数字仍按当前筛选口径展示。 */}

        <div className="kpi-grid">
          <div className="kpi-card">
            <div className="kpi-label">
              <span>已收录帖子</span>
              <Radar size={15} color="var(--accent-cyan)" />
            </div>
            <div className="kpi-value mono">{stats?.total_posts ?? 0}</div>
            {!publicMode && (
              <div className="kpi-sub mono">真实 {stats?.real_posts ?? 0} · 演示 {stats?.demo_posts ?? 0}</div>
            )}
          </div>

          <div className="kpi-card">
            <div className="kpi-label">
              <span>交易记录</span>
              <Server size={15} color="var(--accent-emerald)" />
            </div>
            <div className="kpi-value mono">{stats?.vps_trades ?? 0}</div>
          </div>

          <div className="kpi-card">
            <div className="kpi-label">
              <span>高特征分账号</span>
              <ShieldAlert size={15} color="var(--accent-amber)" />
            </div>
            <div className="kpi-value mono">
              {stats?.suspect_traders ?? 0}
            </div>
            <div className="kpi-sub">同款低买高卖 {stats?.flip_pairs ?? 0} 组</div>
          </div>

          <div className="kpi-card">
            <div className="kpi-label">
              <span>未读预警</span>
              <Bell size={15} color="var(--accent-rose)" />
            </div>
            <div
              className="kpi-value mono"
              style={{ color: displayUnread > 0 ? "var(--status-danger-text)" : undefined }}
            >
              {displayUnread}
              {unreadHasPlus ? "+" : ""}
            </div>
            {publicMode && (
              <div className="kpi-sub">
                {isPublicTruncated
                  ? `仅统计最近 500 条，共 ${alertKeysTotal} 条`
                  : "已读状态仅保存在此浏览器"}
              </div>
            )}
          </div>
        </div>

      </section>

      </HomeBlock>
      {overview.pulse && <HomeBlock title="行情与新帖"><MarketInsights pulse={overview.pulse} onSelect={(vendor, sku) => onNavigateSku(vendor, sku, 7)} /></HomeBlock>}

      {onOpenDeals && overview.pulse && <HomeBlock title="行情日历">
        <MarketCalendar mode={mode} refreshKey={refreshKey} today={overview.pulse.days.at(-1)?.date || ""}
          onSelect={(vendor,sku)=>onNavigateSku(vendor,sku,0)}/>
      </HomeBlock>}

      {!!overview.featured_vendors?.length && <HomeBlock title="重点商家行情">
      <div className="vendor-grid">
        {(overview?.featured_vendors ?? []).map((vc) => (
          <button
            key={vc.vendor}
            className="vendor-card"
            onClick={() => onNavigateSku(vc.vendor, vc.hot_sku?.sku_key)}
          >
            <div className="vendor-card-head">
              <span className="vendor-mark" aria-hidden="true">{vc.display_name.slice(0, 1)}</span>
              <div className="vendor-name">{vc.display_name}</div>

            </div>
            <div className="vendor-metrics">
              <div>
                <div className="vendor-metric-label">交易样本</div>
                <div className="vendor-metric-val mono">{vc.trade_count}</div>
              </div>
              <div>
                <div className="vendor-metric-label">挂单 / 求购</div>
                <div className="vendor-metric-val mono">
                  <span style={{ color: "var(--status-ask-text)" }}>{vc.ask_count}</span>
                  <span style={{ color: "var(--text-muted)" }}> / </span>
                  <span style={{ color: "var(--status-bid-text)" }}>{vc.bid_count}</span>
                </div>
              </div>
              <div>
                <div className="vendor-metric-label">挂单净溢价中位数</div>
                <div className="vendor-metric-val mono" style={{ color: "var(--accent-cyan)" }}>
                  {formatCny(vc.median_premium_cny, true)}
                </div>
              </div>
            </div>
            <div className="vendor-hot-sku">
              <span style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
                <Flame size={13} color="var(--accent-amber)" />
                最热机型：{vc.hot_sku ? vc.hot_sku.sku_label : "暂无行情"}
              </span>
              {vc.hot_sku && <span className="mono">{vc.hot_sku.count} 条</span>}
            </div>
            <ArrowRight className="vendor-arrow" size={17} />
          </button>
        ))}
      </div>

      </HomeBlock>}
      {/* 行情日报 / 周报简报（内嵌于总览页，随 digests 模块策略联动） */}
      {showDigest && (
        <HomeBlock title="每日与每周回顾"><MarketDigestCard
          mode={mode}
          refreshTick={refreshKey}
          onSelectSku={(skuKey) => onNavigateSku("ALL", skuKey)}
          onSelectUser={onNavigateUser}
        /></HomeBlock>
      )}

      {/* 预警中心 */}
      <HomeBlock title="全部预警">
      <div className="panel alert-center" ref={center}>
        <div className="panel-header">
          <div className="panel-title">
            <AlertTriangle size={16} color="var(--accent-amber)" />
            预警中心
            <span className="badge badge-neutral mono">
              {isListReady ? `${useLocalAlertRead && readFilter !== "all" ? "本页 " + effectiveAlerts.length : total} 条` : "—"}
            </span>
          </div>

          <div className="filter-row">
            <select
              className="select-input"
              aria-label="预警类型"
              value={alertType}
              onChange={(e) => setAlertType(e.target.value)}
            >
              <option value="all">全部类型</option>
              <option value="flip_loop">同机低收高出</option>
              <option value="high_freq_trader">高频出货</option>
              <option value="price_spike">高溢价偏离</option>
              <option value="bargain_drop">低价漏油</option>
            </select>

            <select
              className="select-input"
              aria-label="预警级别"
              value={severity}
              onChange={(e) => setSeverity(e.target.value)}
            >
              <option value="all">全部级别</option>
              <option value="high">高关注</option>
              <option value="medium">中关注</option>
              <option value="low">提示</option>
            </select>

            <select
              className="select-input"
              aria-label="已读状态"
              value={readFilter}
              onChange={(e) => setReadFilter(e.target.value)}
            >
              <option value="all">全部状态</option>
              <option value="unread">仅未读</option>
              <option value="read">已读</option>
            </select>

            <button className="btn btn-sm" onClick={() => void handleBatchRead("page")} disabled={pageReadDisabled}>
              <CheckCheck size={14} />本页已读
            </button>
            {!hasActiveFilter && (
              <button className="btn btn-sm btn-ghost" onClick={() => void handleBatchRead("all")}
                disabled={!isListReady || readAllBlockedByCap || displayUnread === 0}>
                {isPublicTruncated ? "最近 500 条全读" : "全部已读"}
              </button>
            )}
          </div>
        </div>

        {loadingAlerts ? (
          <LoadingRows label="加载预警数据中" />
        ) : alertsError ? (
          <div className="empty-state">预警列表加载失败：{alertsError}</div>
        ) : effectiveAlerts.length === 0 ? (
          <EmptyState>暂无符合条件的预警</EmptyState>
        ) : (
          <div className="alert-list">
            {effectiveAlerts.map((item) => (
              <div
                key={item.id}
                className={`alert-item ${item.is_read ? "" : "unread"} sev-${item.severity}`}
              >
                <div className="alert-main">
                  <div className="tag-row">
                    <span className={`badge badge-${item.severity}`}>
                      {SEVERITY_LABELS[item.severity] || item.severity}
                    </span>
                    <span className="badge badge-info">
                      {ALERT_TYPE_LABELS[item.alert_type] || item.alert_type}
                    </span>
                    {item.is_demo && <span className="badge badge-neutral">演示</span>}
                    <span className="mono" style={{ fontSize: 11, color: "var(--text-muted)" }}>
                      {formatShortDate(item.created_at)}
                    </span>
                  </div>
                  <button type="button" className="alert-title" onClick={() => handleAlertClick(item)}>
                    {item.title}
                  </button>
                  <div className="alert-summary">{item.summary}</div>
                </div>

                <div className="alert-actions">
                  {item.sku_key && (
                    <button
                      className="btn btn-ghost btn-sm"
                      onClick={() => onNavigateSku("ALL", item.sku_key || undefined)}
                    >
                      看行情
                    </button>
                  )}
                  {item.creator && (
                    <button
                      className="btn btn-ghost btn-sm"
                      onClick={() => onNavigateUser(item.creator!)}
                    >
                      查此人
                    </button>
                  )}
                  <button
                    className="btn btn-sm"
                    onClick={() => void handleMarkRead(item)}
                    disabled={!isListReady || markReadBlockedByCap}
                    title={
                      markReadBlockedByCap
                        ? "暂时无法标为已读"
                        : item.is_read
                          ? "标为未读"
                          : "标为已读"
                    }
                  >
                    <Check size={13} />
                    {item.is_read ? "已读" : "标记已读"}
                  </button>
                </div>
              </div>
            ))}
            {pageCount > 1 && (
              <div className="alert-pages">
                <button className="btn" disabled={!isListReady || page <= 1} onClick={() => goToPage(page - 1)}>上一页</button>
                <span>第 {page} 页{useLocalAlertRead && readFilter !== "all" ? "" : ` / 共 ${pageCount} 页`}</span>
                <button className="btn" disabled={!isListReady || page >= pageCount} onClick={() => goToPage(page + 1)}>下一页</button>
              </div>
            )}
          </div>
        )}
      </div>
      </HomeBlock>
    </div>
  );
}
