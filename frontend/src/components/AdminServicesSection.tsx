import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Globe,
  Lock,
  Power,
  RefreshCw,
  RotateCcw,
  Search,
  Shield,
  ShieldAlert,
  Sliders,
} from "lucide-react";
import { api, formatDateTime, isAbortError } from "../api";
import type {
  AdminServiceModuleItem,
  AdminServiceRouteItem,
  AdminServicesResponse,
  ServiceAccessMode,
  TabId,
} from "../types";

interface AdminServicesSectionProps {
  onAuthError: (err: unknown, fallback: string) => void;
  onServicePolicyChanged?: (nextRevision?: number) => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

type RouteStatusFilter = "all" | "public" | "admin_only" | "disabled" | "customized";

const FRONTEND_TAB_LABELS: Record<TabId, string> = {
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

function methodBadgeClass(method: string): string {
  switch (method.toUpperCase()) {
    case "GET":
      return "svc-method svc-method-get";
    case "POST":
      return "svc-method svc-method-post";
    case "PUT":
      return "svc-method svc-method-put";
    case "PATCH":
      return "svc-method svc-method-patch";
    case "DELETE":
      return "svc-method svc-method-delete";
    default:
      return "svc-method";
  }
}

function effectiveAccessLabel(route: AdminServiceRouteItem): {
  text: string;
  badgeClass: string;
} {
  if (!route.module_enabled) {
    return { text: "模块已停用", badgeClass: "badge-high" };
  }
  switch (route.effective_access) {
    case "disabled":
      return { text: "已停用 (503)", badgeClass: "badge-high" };
    case "admin_only":
      return { text: "仅管理员", badgeClass: "badge-medium" };
    default:
      return { text: "公开访问", badgeClass: "badge-low" };
  }
}

function moduleCategoryLabel(mod: AdminServiceModuleItem): string {
  if (mod.protected) return "核心受保护";
  if (mod.frontend_tab) {
    return `关联前台：${FRONTEND_TAB_LABELS[mod.frontend_tab] || mod.frontend_tab}`;
  }
  if (mod.module_id === "digests") return "关联前台：总览简报卡片";
  return "后台运维模块";
}

export function AdminServicesSection({
  onAuthError,
  onServicePolicyChanged,
  onNotify,
}: AdminServicesSectionProps) {
  const [snapshot, setSnapshot] = useState<AdminServicesResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [busyModuleId, setBusyModuleId] = useState<string | null>(null);
  const [busyRouteKey, setBusyRouteKey] = useState<string | null>(null);
  const [resetting, setResetting] = useState(false);
  const [confirmResetOpen, setConfirmResetOpen] = useState(false);

  // 路由列表筛选
  const [moduleFilter, setModuleFilter] = useState<string>("all");
  const [statusFilter, setStatusFilter] = useState<RouteStatusFilter>("all");
  const [searchQuery, setSearchQuery] = useState<string>("");

  const loadSeqRef = useRef(0);
  const mutating = busyModuleId !== null || busyRouteKey !== null || resetting;
  const incrementalLocked = Boolean(snapshot?.corrupted);

  const loadSnapshot = useCallback(
    async (signal?: AbortSignal) => {
      const seq = ++loadSeqRef.current;
      setLoading(true);
      setLoadError(null);
      try {
        const res = await api.getAdminServices(signal);
        if (signal?.aborted || seq !== loadSeqRef.current) return;
        setSnapshot(res);
      } catch (err) {
        if (isAbortError(err) || seq !== loadSeqRef.current) return;
        const msg = err instanceof Error ? err.message : "加载服务访问策略失败";
        setLoadError(msg);
        onAuthError(err, "加载服务访问策略失败");
      } finally {
        if (!signal?.aborted && seq === loadSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [onAuthError]
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadSnapshot(controller.signal);
    return () => controller.abort();
  }, [loadSnapshot]);

  const handleToggleModule = async (mod: AdminServiceModuleItem, nextEnabled: boolean) => {
    if (mod.protected || mutating || incrementalLocked) return;
    // 写操作开始立即递增 loadSeq，拦截所有晚到的旧 GET 快照覆盖写回结果
    loadSeqRef.current += 1;
    setLoading(false);
    setBusyModuleId(mod.module_id);
    try {
      const updated = await api.toggleAdminServiceModule(mod.module_id, nextEnabled);
      setSnapshot(updated);
      setLoadError(null);
      onServicePolicyChanged?.(updated.revision);
      onNotify(
        nextEnabled
          ? `服务模块「${mod.label}」已恢复开启并立即生效。`
          : `服务模块「${mod.label}」已停用（关联接口返回 503）。`
      );
    } catch (err) {
      onAuthError(err, `切换模块「${mod.label}」状态失败`);
    } finally {
      setBusyModuleId(null);
    }
  };

  const handleUpdateRoute = async (
    route: AdminServiceRouteItem,
    nextMode: ServiceAccessMode | null
  ) => {
    if (route.protected || mutating || incrementalLocked) return;
    if (nextMode === "public" && route.min_access === "admin_only") {
      onNotify("该接口受最小权限护栏保护，禁止降级为公开访问", true);
      return;
    }
    loadSeqRef.current += 1;
    setLoading(false);
    setBusyRouteKey(route.key);
    try {
      const updated = await api.updateAdminServiceRoute({
        method: route.method,
        path: route.path,
        access_mode: nextMode,
      });
      setSnapshot(updated);
      setLoadError(null);
      onServicePolicyChanged?.(updated.revision);
      if (nextMode === null) {
        onNotify(`接口「${route.label}」已还原为默认策略。`);
      } else {
        const modeText =
          nextMode === "public" ? "公开访问" : nextMode === "admin_only" ? "仅管理员" : "已停用";
        onNotify(`接口「${route.label}」策略已切换为「${modeText}」并热生效。`);
      }
    } catch (err) {
      onAuthError(err, `更新接口「${route.label}」策略失败`);
    } finally {
      setBusyRouteKey(null);
    }
  };

  const handleResetAll = async () => {
    if (mutating) return;
    loadSeqRef.current += 1;
    setLoading(false);
    setResetting(true);
    setConfirmResetOpen(false);
    try {
      const updated = await api.resetAdminServices();
      setSnapshot(updated);
      setLoadError(null);
      onServicePolicyChanged?.(updated.revision);
      onNotify("已清空全部自定义策略，所有服务模块与 API 均已恢复系统默认。");
    } catch (err) {
      onAuthError(err, "恢复默认服务访问策略失败");
    } finally {
      setResetting(false);
    }
  };

  const filteredRoutes = useMemo(() => {
    if (!snapshot) return [];
    const q = searchQuery.trim().toLowerCase();
    return snapshot.routes.filter((r) => {
      if (moduleFilter !== "all" && r.module_id !== moduleFilter) return false;
      if (statusFilter === "customized") {
        if (!r.customized) return false;
      } else if (statusFilter !== "all") {
        if (r.effective_access !== statusFilter) return false;
      }
      if (q) {
        const haystack = `${r.method} ${r.path} ${r.label} ${r.description} ${r.module_label}`.toLowerCase();
        if (!haystack.includes(q)) return false;
      }
      return true;
    });
  }, [snapshot, moduleFilter, statusFilter, searchQuery]);

  const summary = snapshot?.summary;

  return (
    <div className="admin-stack-section">
      {/* 顶部概览与全局操作条 */}
      <section className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Sliders size={16} color="var(--accent-cyan)" />
            服务开关与 API 访问白名单
          </div>
          <div className="svc-header-actions">
            {snapshot && (
              <span className="badge badge-neutral mono">
                Revision #{snapshot.revision}
              </span>
            )}
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => void loadSnapshot()}
              disabled={loading || mutating}
            >
              <RefreshCw size={13} className={loading ? "spin" : ""} />
              刷新
            </button>
            <div className="admin-reset-wrap">
              <button
                type="button"
                className="btn btn-danger btn-sm"
                onClick={() => setConfirmResetOpen((v) => !v)}
                disabled={
                  loading ||
                  mutating ||
                  (!snapshot?.corrupted && (summary?.customized_total ?? 0) === 0)
                }
                title="清空所有模块与接口自定义覆盖，恢复系统默认策略"
              >
                <RotateCcw size={13} />
                {resetting ? "恢复中..." : "恢复默认策略"}
              </button>
              {confirmResetOpen && (
                <div className="admin-reset-popover svc-reset-popover">
                  <div className="admin-reset-title">确认恢复全部默认策略？</div>
                  <p className="svc-reset-desc">
                    将重新开启所有已停用模块，并清除全部接口自定义覆盖（立即热生效）。
                  </p>
                  <div className="svc-reset-btns">
                    <button
                      type="button"
                      className="btn btn-ghost btn-sm"
                      onClick={() => setConfirmResetOpen(false)}
                    >
                      取消
                    </button>
                    <button
                      type="button"
                      className="btn btn-danger btn-sm"
                      onClick={() => void handleResetAll()}
                    >
                      确认重置
                    </button>
                  </div>
                </div>
              )}
            </div>
          </div>
        </div>

        <div className="svc-summary-grid">
          <div className="svc-stat-box">
            <div className="svc-stat-label">服务模块总数</div>
            <div className="svc-stat-val mono">{summary ? summary.total_modules : "—"}</div>
          </div>
          <div className="svc-stat-box">
            <div className="svc-stat-label">已停用模块</div>
            <div
              className={`svc-stat-val mono ${
                (summary?.disabled_modules ?? 0) > 0 ? "status-text-danger" : ""
              }`}
            >
              {summary ? summary.disabled_modules : "—"}
            </div>
          </div>
          <div className="svc-stat-box">
            <div className="svc-stat-label">纳管 API 总数</div>
            <div className="svc-stat-val mono">{summary ? summary.total_routes : "—"}</div>
          </div>
          <div className="svc-stat-box">
            <div className="svc-stat-label">已自定义策略</div>
            <div
              className={`svc-stat-val mono ${
                (summary?.customized_total ?? 0) > 0 ? "status-text-warn" : ""
              }`}
            >
              {summary ? summary.customized_total : "—"}
            </div>
          </div>
        </div>

        {snapshot?.corrupted && (
          <div className="admin-inline-warn" style={{ marginTop: 12 }}>
            <AlertTriangle size={14} style={{ flexShrink: 0 }} />
            <span>
              检测到数据库中服务访问策略 JSON 损坏，服务端已安全回退默认策略且未自动覆写原记录；为防误覆盖已锁定增量开关，请排查后点击右上角「恢复默认策略」重建配置，或执行 CLI <code>python -m app.admin_cli reset-service-policy</code>。
            </span>
          </div>
        )}

        {loadError && (
          <div className="admin-inline-error" style={{ marginTop: 12 }}>
            <span>加载策略失败：{loadError}</span>
          </div>
        )}

        <div className="admin-inline-info" style={{ marginTop: 12 }}>
          <span>
            策略修改持久化至数据库并自动在所有 Worker 间秒级热同步。核心系统与认证模块永久受防锁死保护；管理类与采集写接口受最小权限护栏约束，禁止降级为公开访问。
            {snapshot?.updated_at ? ` · 最近更新：${formatDateTime(snapshot.updated_at)}` : ""}
          </span>
        </div>
      </section>

      {/* 上半区：服务模块总开关卡片网格 */}
      <section className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Power size={16} color="var(--accent-emerald)" />
            服务模块总开关
          </div>
          <span className="admin-meta-foot">
            关闭模块后，其下全部接口将立即返回 503，对应前台导航页签同步隐藏
          </span>
        </div>

        {loading && !snapshot ? (
          <div className="empty-state">正在加载服务模块清单...</div>
        ) : (
          <div className="svc-modules-grid">
            {(snapshot?.modules || []).map((mod) => {
              return (
                <div
                  key={mod.module_id}
                  className={`svc-module-card ${!mod.enabled ? "is-disabled" : ""} ${
                    mod.protected ? "is-protected" : ""
                  }`}
                >
                  <div className="svc-module-head">
                    <div className="svc-module-title-wrap">
                      <span className="svc-module-name">{mod.label}</span>
                      {mod.protected ? (
                        <span
                          className="badge badge-info svc-lock-badge"
                          title="核心系统与认证受防锁死保护，不可关闭"
                        >
                          <Lock size={10} />
                          防锁死保护
                        </span>
                      ) : mod.enabled ? (
                        <span className="badge badge-low">运行中</span>
                      ) : (
                        <span className="badge badge-high">已停用</span>
                      )}
                    </div>

                    {mod.protected ? (
                      <span
                        className="svc-protected-pill"
                        title="核心系统模块受防锁死保护，不可关闭"
                      >
                        <Lock size={13} />
                        <span>已锁定</span>
                      </span>
                    ) : (
                      <label
                        className="toggle-switch"
                        title={
                          incrementalLocked
                            ? "策略 JSON 损坏已锁定增量修改，请先点击「恢复默认策略」"
                            : mod.enabled
                              ? `点击停用「${mod.label}」模块`
                              : `点击恢复开启「${mod.label}」模块`
                        }
                      >
                        <input
                          type="checkbox"
                          aria-label={`切换服务模块 ${mod.label}`}
                          checked={mod.enabled}
                          disabled={mutating || incrementalLocked}
                          onChange={(e) => void handleToggleModule(mod, e.target.checked)}
                        />
                        <span className="toggle-slider" />
                      </label>
                    )}
                  </div>

                  <p className="svc-module-desc">{mod.description}</p>

                  <div className="svc-module-foot">
                    <span className="badge badge-neutral">{moduleCategoryLabel(mod)}</span>
                    <div className="svc-module-counts mono">
                      <span>{mod.route_count} 个接口</span>
                      {mod.customized_route_count > 0 && (
                        <span className="status-text-warn">
                          · {mod.customized_route_count} 项自定义
                        </span>
                      )}
                    </div>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* 下半区：API 接口访问控制列表 */}
      <section className="panel">
        <div className="panel-header">
          <div className="panel-title">
            <Shield size={16} color="var(--accent-violet)" />
            API 接口访问控制列表
          </div>
          <span className="admin-meta-foot mono">
            显示 {filteredRoutes.length} / {snapshot?.routes.length ?? 0} 条接口
          </span>
        </div>

        {/* 筛选栏 */}
        <div className="svc-filter-bar">
          <div className="svc-filter-item">
            <select
              className="select-input"
              aria-label="按服务模块筛选"
              value={moduleFilter}
              onChange={(e) => setModuleFilter(e.target.value)}
            >
              <option value="all">全部模块</option>
              {(snapshot?.modules || []).map((m) => (
                <option key={m.module_id} value={m.module_id}>
                  {m.label} ({m.route_count})
                </option>
              ))}
            </select>
          </div>

          <div className="svc-filter-item">
            <select
              className="select-input"
              aria-label="按访问状态筛选"
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value as RouteStatusFilter)}
            >
              <option value="all">全部状态</option>
              <option value="public">公开访问</option>
              <option value="admin_only">仅管理员</option>
              <option value="disabled">已停用</option>
              <option value="customized">已自定义</option>
            </select>
          </div>

          <div className="svc-search-wrap">
            <Search size={14} className="svc-search-icon" />
            <input
              type="text"
              className="text-input svc-search-input"
              placeholder="搜索路径模板、接口名称或说明..."
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
            />
          </div>
        </div>

        {loading && !snapshot ? (
          <div className="empty-state">正在加载 API 接口清单...</div>
        ) : filteredRoutes.length === 0 ? (
          <div className="empty-state">未找到匹配当前筛选条件的 API 接口</div>
        ) : (
          <div className="svc-routes-list">
            {filteredRoutes.map((route) => {
              const eff = effectiveAccessLabel(route);
              const selectedMode: ServiceAccessMode =
                route.override_access ?? route.default_access;
              const publicForbidden = route.min_access === "admin_only";

              return (
                <div
                  key={route.key}
                  className={`svc-route-row ${route.protected ? "is-protected" : ""} ${
                    !route.module_enabled ? "is-module-off" : ""
                  }`}
                >
                  <div className="svc-route-main">
                    <div className="svc-route-top">
                      <span className={methodBadgeClass(route.method)}>{route.method}</span>
                      <code className="svc-route-path">{route.path}</code>
                      <span className="badge badge-neutral">{route.module_label}</span>
                      <span className={`badge ${eff.badgeClass}`}>{eff.text}</span>
                      {route.customized && !route.protected && (
                        <span className="badge badge-info">已自定义</span>
                      )}
                      {route.protected && (
                        <span
                          className="badge badge-info svc-lock-badge"
                          title="核心接口受防锁死保护，不可修改策略或停用"
                        >
                          <Lock size={10} />
                          已锁定
                        </span>
                      )}
                    </div>
                    <div className="svc-route-meta">
                      <span className="svc-route-label">{route.label}</span>
                      <span className="svc-route-desc">{route.description}</span>
                    </div>
                    {route.local_state_write &&
                      snapshot?.public_mode &&
                      !route.customized && (
                        <div className="svc-route-hint">
                          <ShieldAlert size={12} />
                          <span>
                            公开模式默认仅使用浏览器本地存储（服务端返回 403）；设为「仅管理员」后管理员可写入服务端并读取服务端列表。
                          </span>
                        </div>
                      )}
                  </div>

                  <div className="svc-route-actions">
                    {route.protected ? (
                      <div
                        className="svc-route-locked-box"
                        title="核心受保护接口不允许修改访问策略或停用"
                      >
                        <Lock size={13} />
                        <span>
                          {route.default_access === "public" ? "固定公开" : "固定仅管理员"}
                        </span>
                      </div>
                    ) : (
                      <>
                        <div
                          className="segmented svc-mode-switch"
                          role="group"
                          aria-label={`${route.label} 访问模式`}
                        >
                          <button
                            type="button"
                            className={selectedMode === "public" ? "active" : ""}
                            disabled={mutating || incrementalLocked || publicForbidden}
                            title={
                              incrementalLocked
                                ? "策略 JSON 损坏已锁定增量修改，请先点击「恢复默认策略」"
                                : publicForbidden
                                  ? "受最小权限护栏保护，管理与核心写接口禁止降级为公开访问"
                                  : "设为公开免登访问"
                            }
                            onClick={() => void handleUpdateRoute(route, "public")}
                          >
                            <Globe size={11} style={{ verticalAlign: "-1px", marginRight: 3 }} />
                            公开
                          </button>
                          <button
                            type="button"
                            className={selectedMode === "admin_only" ? "active" : ""}
                            disabled={mutating || incrementalLocked}
                            title={
                              incrementalLocked
                                ? "策略 JSON 损坏已锁定增量修改，请先点击「恢复默认策略」"
                                : "仅允许已认证管理员（Session Cookie 或 ADMIN_TOKEN）调用"
                            }
                            onClick={() => void handleUpdateRoute(route, "admin_only")}
                          >
                            <CheckCircle2
                              size={11}
                              style={{ verticalAlign: "-1px", marginRight: 3 }}
                            />
                            仅管理员
                          </button>
                          <button
                            type="button"
                            className={`svc-mode-disabled-btn ${
                              selectedMode === "disabled" ? "active" : ""
                            }`}
                            disabled={mutating || incrementalLocked}
                            title={
                              incrementalLocked
                                ? "策略 JSON 损坏已锁定增量修改，请先点击「恢复默认策略」"
                                : "临时停用该接口（所有请求返回 HTTP 503）"
                            }
                            onClick={() => void handleUpdateRoute(route, "disabled")}
                          >
                            停用
                          </button>
                        </div>

                        {route.customized && (
                          <button
                            type="button"
                            className="btn btn-ghost btn-sm"
                            disabled={mutating || incrementalLocked}
                            title="清除自定义覆盖，恢复该接口默认策略"
                            onClick={() => void handleUpdateRoute(route, null)}
                          >
                            <RotateCcw size={12} />
                            还原默认
                          </button>
                        )}
                      </>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}
