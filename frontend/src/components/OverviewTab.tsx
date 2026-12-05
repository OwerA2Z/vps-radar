import { useCallback, useEffect, useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  Bell,
  Check,
  CheckCheck,
  Flame,
  Radar,
  Server,
  ShieldAlert,
} from "lucide-react";
import { api, formatCny, formatShortDate, isAbortError } from "../api";
import { localPrefs } from "../storage";
import type { AlertItem, DataMode, OverviewResponse } from "../types";

interface OverviewTabProps {
  mode: DataMode;
  publicMode: boolean;
  overview: OverviewResponse | null;
  refreshKey: number;
  onNavigateSku: (vendor: string, skuKey?: string) => void;
  onNavigateUser: (creator: string) => void;
  onAlertsChanged: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

const ALERT_TYPE_LABELS: Record<string, string> = {
  flip_loop: "同机低收高出",
  high_freq_trader: "高频出货",
  price_spike: "高溢价偏离",
  bargain_drop: "低价漏油",
};

const SEVERITY_LABELS: Record<string, string> = {
  high: "高关注",
  medium: "中关注",
  low: "提示",
};

function getAlertKey(item: AlertItem): string {
  return item.alert_key || String(item.id);
}

export function OverviewTab({
  mode,
  publicMode,
  overview,
  refreshKey,
  onNavigateSku,
  onNavigateUser,
  onAlertsChanged,
  onNotify,
}: OverviewTabProps) {
  const [rawAlerts, setRawAlerts] = useState<AlertItem[]>([]);
  const [loadedQueryKey, setLoadedQueryKey] = useState<string | null>(null);
  const [alertsError, setAlertsError] = useState<string | null>(null);
  const [readKeys, setReadKeys] = useState<Set<string>>(() => localPrefs.getReadAlerts());
  const [alertType, setAlertType] = useState("all");
  const [severity, setSeverity] = useState("all");
  const [readFilter, setReadFilter] = useState("all");
  const [loadingAlerts, setLoadingAlerts] = useState(false);

  // 公开模式下 readFilter 仅本地过滤，不触发重复网络请求
  const serverReadParam = publicMode ? "all" : readFilter;
  const currentQueryKey = `${mode}|${alertType}|${severity}|${serverReadParam}`;
  const isListReady = !loadingAlerts && loadedQueryKey === currentQueryKey;

  useEffect(() => {
    const controller = new AbortController();
    setLoadingAlerts(true);
    setAlertsError(null);

    api
      .getAlerts(
        mode,
        {
          alert_type: alertType,
          severity,
          is_read: serverReadParam,
        },
        controller.signal
      )
      .then((res) => {
        setRawAlerts(res.items);
        setLoadedQueryKey(currentQueryKey);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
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
  }, [mode, alertType, severity, serverReadParam, currentQueryKey, refreshKey, onNotify]);

  const effectiveAlerts = useMemo(() => {
    if (loadedQueryKey !== currentQueryKey) return [];
    const mapped = rawAlerts.map((item) => ({
      ...item,
      is_read: publicMode ? readKeys.has(getAlertKey(item)) : item.is_read,
    }));
    if (readFilter === "unread") return mapped.filter((a) => !a.is_read);
    if (readFilter === "read") return mapped.filter((a) => a.is_read);
    return mapped;
  }, [rawAlerts, loadedQueryKey, currentQueryKey, readKeys, publicMode, readFilter]);

  // 公开模式顶部未读 KPI 统一基于 overview.alert_keys（全量有效预警集合，不受分页与筛选截断影响）
  const allPublicAlertKeys = useMemo(() => overview?.alert_keys ?? [], [overview?.alert_keys]);

  const localUnreadCount = useMemo(
    () => allPublicAlertKeys.filter((key) => !readKeys.has(key)).length,
    [allPublicAlertKeys, readKeys]
  );

  const hasActiveFilter = alertType !== "all" || severity !== "all" || readFilter !== "all";
  const isScopedReadAll = publicMode && hasActiveFilter;

  const handleMarkRead = useCallback(
    async (item: AlertItem) => {
      if (!isListReady) return;
      const nextRead = !item.is_read;
      if (publicMode) {
        const updated = localPrefs.setAlertRead(getAlertKey(item), nextRead);
        setReadKeys(new Set(updated));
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
    [isListReady, publicMode, onAlertsChanged, onNotify]
  );

  const handleReadAll = useCallback(async () => {
    if (!isListReady) return;

    if (publicMode) {
      const keysToMark = isScopedReadAll
        ? effectiveAlerts.map(getAlertKey)
        : Array.from(new Set([...allPublicAlertKeys, ...effectiveAlerts.map(getAlertKey)]));
      const updated = localPrefs.markAlertsRead(keysToMark);
      setReadKeys(new Set(updated));
      return;
    }

    try {
      await api.markAllAlertsRead(mode);
      setRawAlerts((prev) => prev.map((a) => ({ ...a, is_read: true })));
      onAlertsChanged();
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "批量标记已读失败", true);
    }
  }, [
    isListReady,
    publicMode,
    isScopedReadAll,
    allPublicAlertKeys,
    effectiveAlerts,
    mode,
    onAlertsChanged,
    onNotify,
  ]);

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
  const displayUnread = publicMode ? localUnreadCount : stats?.unread_alerts ?? 0;
  const readAllDisabled =
    !isListReady ||
    (publicMode
      ? isScopedReadAll
        ? effectiveAlerts.every((a) => a.is_read)
        : localUnreadCount === 0
      : (stats?.unread_alerts ?? 0) === 0 && effectiveAlerts.every((a) => a.is_read));

  return (
    <div>
      {/* 核心指标卡 */}
      <div className="kpi-grid">
        <div className="kpi-card">
          <div className="kpi-label">
            <span>监控全站帖数</span>
            <Radar size={15} color="#38bdf8" />
          </div>
          <div className="kpi-value mono">{stats?.total_posts ?? 0}</div>
          <div className="kpi-sub mono">
            {publicMode
              ? "官方 RSS 持续实时积累"
              : `真实 ${stats?.real_posts ?? 0} · 演示 ${stats?.demo_posts ?? 0}`}
          </div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>结构化 VPS 交易</span>
            <Server size={15} color="#10b981" />
          </div>
          <div className="kpi-value mono">{stats?.vps_trades ?? 0}</div>
          <div className="kpi-sub">已自动剔除礼品卡/拼车等非 VPS 帖</div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>高特征账号 / 低收高出记录</span>
            <ShieldAlert size={15} color="#f59e0b" />
          </div>
          <div className="kpi-value mono">
            {stats?.suspect_traders ?? 0}
            <span style={{ fontSize: 14, color: "var(--text-muted)", marginLeft: 8 }}>
              / {stats?.flip_pairs ?? 0} 组
            </span>
          </div>
          <div className="kpi-sub">同用户同 SKU 先收后出自动配对</div>
        </div>

        <div className="kpi-card">
          <div className="kpi-label">
            <span>未读雷达预警</span>
            <Bell size={15} color="#ef4444" />
          </div>
          <div className="kpi-value mono" style={{ color: displayUnread > 0 ? "#fca5a5" : undefined }}>
            {displayUnread}
          </div>
          <div className="kpi-sub">
            {publicMode ? "已读状态仅保存于当前浏览器" : "低收高出 / 高频 / 高溢价 / 低价漏油"}
          </div>
        </div>
      </div>

      {/* 三大重点商家快捷卡 */}
      <div className="vendor-grid">
        {(overview?.featured_vendors ?? []).map((vc) => (
          <button
            key={vc.vendor}
            className="vendor-card"
            onClick={() => onNavigateSku(vc.vendor, vc.hot_sku?.sku_key)}
          >
            <div className="vendor-card-head">
              <div className="vendor-name">{vc.display_name}</div>
              <span className="badge badge-info">
                重点追踪 <ArrowRight size={12} />
              </span>
            </div>
            <div className="vendor-metrics">
              <div>
                <div className="vendor-metric-label">交易样本</div>
                <div className="vendor-metric-val mono">{vc.trade_count}</div>
              </div>
              <div>
                <div className="vendor-metric-label">挂单 / 求购</div>
                <div className="vendor-metric-val mono">
                  <span style={{ color: "#fda4af" }}>{vc.ask_count}</span>
                  <span style={{ color: "var(--text-muted)" }}> / </span>
                  <span style={{ color: "#6ee7b7" }}>{vc.bid_count}</span>
                </div>
              </div>
              <div>
                <div className="vendor-metric-label">挂单净溢价中位数</div>
                <div className="vendor-metric-val mono" style={{ color: "#38bdf8" }}>
                  {formatCny(vc.median_premium_cny, true)}
                </div>
              </div>
            </div>
            <div className="vendor-hot-sku">
              <span style={{ display: "inline-flex", alignItems: "center", gap: 5 }}>
                <Flame size={13} color="#f59e0b" />
                最热机型：{vc.hot_sku ? vc.hot_sku.sku_label : "暂无行情"}
              </span>
              {vc.hot_sku && <span className="mono">{vc.hot_sku.count} 条</span>}
            </div>
          </button>
        ))}
      </div>

      {/* 预警中心 */}
      <div className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <AlertTriangle size={16} color="#f59e0b" />
            Web 预警中心
            <span className="badge badge-neutral mono">
              {isListReady ? `${effectiveAlerts.length} 条` : "—"}
            </span>
          </div>

          <div className="filter-row">
            <select
              className="select-input"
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
              value={readFilter}
              onChange={(e) => setReadFilter(e.target.value)}
            >
              <option value="all">全部状态</option>
              <option value="unread">仅未读</option>
              <option value="read">已读</option>
            </select>

            <button
              className="btn btn-sm"
              onClick={() => void handleReadAll()}
              disabled={readAllDisabled}
            >
              <CheckCheck size={14} />
              {isScopedReadAll ? "当前列表全读" : "一键全读"}
            </button>
          </div>
        </div>

        {loadingAlerts ? (
          <div className="empty-state">加载预警数据中...</div>
        ) : alertsError ? (
          <div className="empty-state">预警列表加载失败：{alertsError}</div>
        ) : effectiveAlerts.length === 0 ? (
          <div className="empty-state">
            {publicMode
              ? "当前筛选条件下暂无预警，后台 Worker 正在持续监控官方 RSS。"
              : "当前筛选条件下暂无预警。可点击顶部「立即同步 RSS」拉取最新行情，或点击「导入演示数据」体验完整雷达。"}
          </div>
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
                  <div className="alert-title" onClick={() => handleAlertClick(item)}>
                    {item.title}
                  </div>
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
                    disabled={!isListReady}
                    title={item.is_read ? "标为未读" : "标为已读"}
                  >
                    <Check size={13} />
                    {item.is_read ? "已读" : "标记已读"}
                  </button>
                </div>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
