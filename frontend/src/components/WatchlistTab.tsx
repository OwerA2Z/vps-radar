import { LoadingRows, EmptyState } from "./PageFeedback";
import { type ChangeEvent, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  Download,
  GitCompare,
  RefreshCw,
  Star,
  Trash2,
  Upload,
  UserSearch,
} from "lucide-react";
import {
  api,
  formatCny,
  formatShortDate,
  isAbortError,
  queryTradersByCreatorsBatched,
} from "../api";
import { ALERT_TYPE_LABELS, RISK_LABEL, RISK_SCORE_COLOR, SEVERITY_LABELS } from "../constants";
import {
  exportLocalPrefsWithMeta,
  importLocalPrefs,
  localPrefs,
  MAX_IMPORT_BYTES,
  parseAndValidatePrefsImport,
} from "../storage";
import type {
  AlertItem,
  DataMode,
  SkuSummary,
  TraderItem,
  WatchlistCapability,
  WatchlistImportMode,
} from "../types";
import {
  evaluateWatchlistWriteGuard,
  type WatchlistStorageKind,
} from "../utils/serviceAccess";

interface WatchlistTabProps {
  mode: DataMode;
  publicMode: boolean;
  watchlistCap?: WatchlistCapability;
  serviceRevision?: number;
  refreshKey: number;
  prefsVersion: number;
  onPrefsChanged: () => void;
  onNavigateSku: (vendor: string, skuKey?: string) => void;
  onCompareSkus: (skuKeys: string[]) => void;
  onNavigateUser: (creator: string) => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

const MAX_IMPORT_FILE_BYTES = MAX_IMPORT_BYTES;

export function WatchlistTab({
  mode,
  publicMode,
  watchlistCap,
  serviceRevision = 0,
  refreshKey,
  prefsVersion,
  onPrefsChanged,
  onNavigateSku,
  onCompareSkus,
  onNavigateUser,
  onNotify,
}: WatchlistTabProps) {
  const effectiveCap: WatchlistCapability = watchlistCap ?? {
    readable: true,
    can_create: !publicMode,
    can_import: !publicMode,
    can_delete: !publicMode,
    use_server_storage: !publicMode,
  };
  const useLocalWatchlist = !effectiveCap.use_server_storage;
  const expectedStorage: WatchlistStorageKind = useLocalWatchlist ? "local" : "server";
  const [watchedSkuKeys, setWatchedSkuKeys] = useState<string[]>([]);
  const [watchedUserNames, setWatchedUserNames] = useState<string[]>([]);
  const [loadedStorage, setLoadedStorage] = useState<WatchlistStorageKind | null>(null);
  const [reloadTick, setReloadTick] = useState(0);
  const [allSkus, setAllSkus] = useState<SkuSummary[]>([]);
  const [allTraders, setAllTraders] = useState<TraderItem[]>([]);
  const [tradersLoading, setTradersLoading] = useState(false);
  const [tradersError, setTradersError] = useState<string | null>(null);
  const [allAlerts, setAllAlerts] = useState<AlertItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyKey, setBusyKey] = useState<string | null>(null);

  const writeGuard = evaluateWatchlistWriteGuard({
    expectedStorage,
    loadedStorage,
    loading,
  });
  const canImportCurrent = writeGuard.allowed && (useLocalWatchlist || effectiveCap.can_import);
  const canDeleteCurrent = writeGuard.allowed && (useLocalWatchlist || effectiveCap.can_delete);

  const [importOpen, setImportOpen] = useState(false);
  const [importText, setImportText] = useState("");
  const [importMode, setImportMode] = useState<WatchlistImportMode>("merge");
  const [importBusy, setImportBusy] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  const fileInputRef = useRef<HTMLInputElement | null>(null);

  // 1. 关注列表、机型与预警流独立加载，显式追踪实际加载来源以防读本地却写全局
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setLoadedStorage(null);

    const loadCore = async () => {
      try {
        const [skusRes, alertsRes, serverWatch] = await Promise.all([
          api.getSkus(mode, "ALL", controller.signal),
          api.getAlerts(mode, {}, controller.signal),
          useLocalWatchlist
            ? Promise.resolve(null)
            : api.getWatchlist({
                minRevision: serviceRevision > 0 ? serviceRevision : undefined,
                signal: controller.signal,
              }),
        ]);
        if (controller.signal.aborted) return;

        let nextSkus: string[] = [];
        let nextUsers: string[] = [];
        let actualStorage: WatchlistStorageKind = "local";
        if (useLocalWatchlist) {
          nextSkus = Array.from(localPrefs.getWatchedSkus());
          nextUsers = Array.from(localPrefs.getWatchedUsers());
          actualStorage = "local";
        } else if (serverWatch && serverWatch.storage === "server") {
          for (const item of serverWatch.items) {
            if (item.target_type === "sku" && !nextSkus.includes(item.target_value)) {
              nextSkus.push(item.target_value);
            } else if (item.target_type === "user" && !nextUsers.includes(item.target_value)) {
              nextUsers.push(item.target_value);
            }
          }
          actualStorage = "server";
        } else {
          // 预期服务端存储但接口返回 browser_local：标记实际来源为 local，由 writeGuard 锁定全部写入
          nextSkus = Array.from(localPrefs.getWatchedSkus());
          nextUsers = Array.from(localPrefs.getWatchedUsers());
          actualStorage = "local";
        }

        setAllSkus(skusRes.items);
        setAllAlerts(alertsRes.items);
        setWatchedSkuKeys(nextSkus);
        setWatchedUserNames(nextUsers);
        setLoadedStorage(actualStorage);
      } catch (err) {
        if (isAbortError(err)) return;
        onNotify(err instanceof Error ? err.message : "加载我的关注看板失败", true);
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      }
    };

    void loadCore();
    return () => controller.abort();
  }, [mode, useLocalWatchlist, serviceRevision, refreshKey, prefsVersion, reloadTick, onNotify]);

  // 2. 关注用户评分按「每批 <= 50 人 且 编码后 query <= 1800 字节」分批拉取，单批失败保留其他成功批次结果
  const watchedUsersKey = useMemo(() => watchedUserNames.join("\u0000"), [watchedUserNames]);

  useEffect(() => {
    if (watchedUserNames.length === 0) {
      setAllTraders([]);
      setTradersError(null);
      setTradersLoading(false);
      return;
    }

    const controller = new AbortController();
    setTradersLoading(true);
    setTradersError(null);

    const loadTradersBatched = async () => {
      try {
        const res = await queryTradersByCreatorsBatched(
          { mode, creators: watchedUserNames },
          controller.signal
        );
        if (controller.signal.aborted) return;
        setAllTraders(res.items);
        if (res.failedBatches > 0) {
          setTradersError(
            res.items.length > 0
              ? `部分关注用户评分加载失败（${res.failedBatches}/${res.totalBatches} 批），已保留其余成功数据`
              : res.firstError || "加载关注用户评分失败"
          );
        }
      } catch (err) {
        if (isAbortError(err)) return;
        setAllTraders([]);
        setTradersError(err instanceof Error ? err.message : "加载关注用户评分失败");
      } finally {
        if (!controller.signal.aborted) {
          setTradersLoading(false);
        }
      }
    };

    void loadTradersBatched();
    return () => controller.abort();
  }, [mode, watchedUsersKey, refreshKey]);

  // 复用已加载的机型列表，不为每个推荐单独请求行情。
  const recommendations = useMemo(() => allSkus
    .filter(sku => sku.baseline_fallback !== "ineligible" && sku.total_count > 0)
    .sort((a, b) => b.total_count - a.total_count).slice(0, 3), [allSkus]);
  const [alertScope, setAlertScope] = useState<"all" | "sku" | "user">("all");

  const skuMap = useMemo(() => {
    const map = new Map<string, SkuSummary>();
    for (const s of allSkus) map.set(s.sku_key, s);
    return map;
  }, [allSkus]);

  const traderMap = useMemo(() => {
    const map = new Map<string, TraderItem>();
    for (const t of allTraders) map.set(t.creator, t);
    return map;
  }, [allTraders]);

  const relatedAlerts = useMemo(() => {
    const skuSet = new Set(watchedSkuKeys);
    const userSet = new Set(watchedUserNames);
    if (skuSet.size === 0 && userSet.size === 0) return [];
    return allAlerts.filter(
      (a) => (a.sku_key && skuSet.has(a.sku_key)) || (a.creator && userSet.has(a.creator))
    );
  }, [allAlerts, watchedSkuKeys, watchedUserNames]);

  const scopedAlerts = relatedAlerts.filter(item => alertScope === "all" || (alertScope === "sku"
    ? item.sku_key && watchedSkuKeys.includes(item.sku_key)
    : item.creator && watchedUserNames.includes(item.creator)));

  const handleUnwatchSku = async (skuKey: string) => {
    const k = `sku:${skuKey}`;
    if (busyKey === k) return;
    if (!writeGuard.allowed) {
      onNotify(writeGuard.reason || "请先刷新关注列表", true);
      return;
    }
    if (useLocalWatchlist) {
      try {
        if (localPrefs.getWatchedSkus().has(skuKey)) {
          localPrefs.toggleWatchedSku(skuKey);
        }
        setWatchedSkuKeys(Array.from(localPrefs.getWatchedSkus()));
        onPrefsChanged();
        onNotify(`已取消关注机型 ${skuKey}`);
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "取消关注机型失败，请检查浏览器存储权限", true);
      }
      return;
    }
    if (!effectiveCap.can_delete) {
      onNotify("暂时无法取消关注", true);
      return;
    }
    setBusyKey(k);
    try {
      await api.removeWatch("sku", skuKey);
      setWatchedSkuKeys((prev) => prev.filter((x) => x !== skuKey));
      onPrefsChanged();
      onNotify(`已取消关注机型 ${skuKey}`);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "取消关注机型失败", true);
    } finally {
      setBusyKey(null);
    }
  };

  const handleUnwatchUser = async (creator: string) => {
    const k = `user:${creator}`;
    if (busyKey === k) return;
    if (!writeGuard.allowed) {
      onNotify(writeGuard.reason || "请先刷新关注列表", true);
      return;
    }
    if (useLocalWatchlist) {
      try {
        if (localPrefs.getWatchedUsers().has(creator)) {
          localPrefs.toggleWatchedUser(creator);
        }
        setWatchedUserNames(Array.from(localPrefs.getWatchedUsers()));
        onPrefsChanged();
        onNotify(`已取消关注用户 ${creator}`);
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "取消关注用户失败，请检查浏览器存储权限", true);
      }
      return;
    }
    if (!effectiveCap.can_delete) {
      onNotify("暂时无法取消关注", true);
      return;
    }
    setBusyKey(k);
    try {
      await api.removeWatch("user", creator);
      setWatchedUserNames((prev) => prev.filter((x) => x !== creator));
      onPrefsChanged();
      onNotify(`已取消关注用户 ${creator}`);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "取消关注用户失败", true);
    } finally {
      setBusyKey(null);
    }
  };

  const handleExportJson = () => {
    const exported = exportLocalPrefsWithMeta({
      watched_skus: watchedSkuKeys,
      watched_users: watchedUserNames,
    });
    const blob = new Blob([exported.json], { type: "application/json;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `vps-radar-watchlist-${new Date().toISOString().slice(0, 10)}.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    URL.revokeObjectURL(url);

    const truncNotes: string[] = [];
    if (exported.truncated.skus > 0) truncNotes.push(`机型截断 ${exported.truncated.skus} 条`);
    if (exported.truncated.users > 0) truncNotes.push(`用户截断 ${exported.truncated.users} 条`);
    if (exported.truncated.read_alerts > 0) {
      truncNotes.push(`已读预警截断 ${exported.truncated.read_alerts} 条`);
    }
    if (truncNotes.length > 0 || exported.trimmedForBytes) {
      const reason = exported.trimmedForBytes
        ? "已按 256KB 体积与单次导入上限优先裁剪较旧记录"
        : "超出单次导入上限已截断";
      onNotify(
        `已导出 ${exported.exportedSkus} 机型 / ${exported.exportedUsers} 用户（${reason}：${truncNotes.join("、")}，确保可直接导回）`
      );
    } else {
      onNotify(`已导出 ${exported.exportedSkus} 个关注机型与 ${exported.exportedUsers} 位关注用户`);
    }
  };

  const handleFileChange = (e: ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    setImportError(null);
    if (file.size > MAX_IMPORT_FILE_BYTES) {
      setImportError("文件体积超过 256KB 上限，已拒绝读取");
      e.target.value = "";
      return;
    }
    const reader = new FileReader();
    reader.onload = () => {
      setImportText(typeof reader.result === "string" ? reader.result : "");
    };
    reader.onerror = () => {
      setImportError("读取文件失败，请重试或直接粘贴 JSON 内容");
    };
    reader.readAsText(file, "utf-8");
    e.target.value = "";
  };

  const handleImportSubmit = async () => {
    if (importBusy) return;
    if (!writeGuard.allowed) {
      const msg = writeGuard.reason || "请先刷新关注列表再导入";
      setImportError(msg);
      onNotify(msg, true);
      return;
    }
    setImportError(null);
    let parsed;
    try {
      parsed = parseAndValidatePrefsImport(importText, importMode);
    } catch (err) {
      setImportError(err instanceof Error ? err.message : "配置校验失败");
      return;
    }

    if (useLocalWatchlist) {
      try {
        const updated = importLocalPrefs(parsed, importMode);
        setWatchedSkuKeys(Array.from(updated.skus));
        setWatchedUserNames(Array.from(updated.users));
        setImportOpen(false);
        setImportText("");
        onPrefsChanged();
        onNotify(
          `已完成本地偏好${importMode === "replace" ? "覆盖" : "合并"}导入：${updated.skus.size} 机型 / ${updated.users.size} 用户`
        );
      } catch (err) {
        const msg = err instanceof Error ? err.message : "无法在此浏览器保存关注列表";
        setImportError(msg);
        onNotify(msg, true);
      }
      return;
    }

    if (!effectiveCap.can_import) {
      const msg = "暂时无法导入关注列表";
      setImportError(msg);
      onNotify(msg, true);
      return;
    }

    setImportBusy(true);
    try {
      const payload: { mode: WatchlistImportMode; skus?: string[]; users?: string[] } = {
        mode: importMode,
      };
      if (parsed.watched_skus !== undefined) {
        payload.skus = parsed.watched_skus;
      }
      if (parsed.watched_users !== undefined) {
        payload.users = parsed.watched_users;
      }
      const res = await api.importWatchlist(payload);
      if (res.items_redacted) {
        setReloadTick((t) => t + 1);
      } else {
        const sks = res.items.filter((i) => i.target_type === "sku").map((i) => i.target_value);
        const usrs = res.items.filter((i) => i.target_type === "user").map((i) => i.target_value);
        setWatchedSkuKeys(sks);
        setWatchedUserNames(usrs);
      }
      setImportOpen(false);
      setImportText("");
      onPrefsChanged();
      onNotify(
        `关注列表已完成${importMode === "replace" ? "覆盖" : "合并"}导入：${res.imported_skus} 机型 / ${res.imported_users} 用户`
      );
    } catch (err) {
      const msg = err instanceof Error ? err.message : "导入关注列表失败";
      setImportError(msg);
      onNotify(msg, true);
    } finally {
      setImportBusy(false);
    }
  };

  return (
    <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
      {/* 顶部操作条 */}
      <div className="panel">
        <div className="panel-header" style={{ marginBottom: importOpen ? 14 : 0 }}>
          <div className="panel-title">
            <Star size={16} color="var(--accent-amber)" fill="var(--accent-amber)" />
            我的关注
            {useLocalWatchlist && <span className="badge badge-info">仅保存在此浏览器</span>}
            <span className="badge badge-neutral mono">
              {watchedSkuKeys.length} 机型 · {watchedUserNames.length} 用户 · {relatedAlerts.length} 预警
            </span>
          </div>

          <div className="tag-row">
            {watchedSkuKeys.length >= 2 && (
              <button
                type="button"
                className="btn btn-sm btn-primary"
                onClick={() => onCompareSkus(watchedSkuKeys.slice(0, 4))}
              >
                <GitCompare size={13} />
                同屏对比关注机型（{Math.min(4, watchedSkuKeys.length)} 台）
              </button>
            )}
            <button type="button" className="btn btn-sm" onClick={handleExportJson}>
              <Download size={13} />
              导出 JSON
            </button>
            <button
              type="button"
              className={`btn btn-sm ${importOpen ? "btn-primary" : ""}`}
              disabled={!canImportCurrent}
              title={
                !writeGuard.allowed
                  ? writeGuard.reason || undefined
                  : canImportCurrent
                    ? undefined
                    : "暂时无法导入关注列表"
              }
              onClick={() => {
                setImportOpen((v) => !v);
                setImportError(null);
              }}
            >
              <Upload size={13} />
              导入 JSON
            </button>
          </div>
        </div>

        {writeGuard.mismatch && (
          <div
            className="admin-inline-warn"
            style={{
              marginTop: 10,
              justifyContent: "space-between",
              alignItems: "center",
              flexWrap: "wrap",
            }}
          >
            <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
              <AlertTriangle size={14} style={{ flexShrink: 0 }} />
              {writeGuard.reason}
            </span>
            <button
              type="button"
              className="btn btn-sm btn-primary"
              onClick={() => setReloadTick((t) => t + 1)}
            >
              <RefreshCw size={12} />
              刷新列表
            </button>
          </div>
        )}

        {importOpen && (
          <div className="watchlist-import-box">
            <div className="panel-header" style={{ marginBottom: 10 }}>
              <div style={{ fontSize: 13, fontWeight: 600 }}>导入关注与偏好</div>
              <div className="tag-row">
                <div className="segmented">
                  <button
                    type="button"
                    className={importMode === "merge" ? "active" : ""}
                    onClick={() => setImportMode("merge")}
                  >
                    合并导入（保留现有）
                  </button>
                  <button
                    type="button"
                    className={importMode === "replace" ? "active" : ""}
                    onClick={() => setImportMode("replace")}
                  >
                    覆盖导入（清空原列表）
                  </button>
                </div>
                <input
                  ref={fileInputRef}
                  type="file"
                  accept=".json,application/json"
                  style={{ display: "none" }}
                  onChange={handleFileChange}
                />
                <button
                  type="button"
                  className="btn btn-sm"
                  onClick={() => fileInputRef.current?.click()}
                >
                  选择 JSON 文件
                </button>
              </div>
            </div>

            <textarea
              className="text-input admin-textarea mono"
              rows={5}
              placeholder="粘贴之前导出的 JSON 内容"
              value={importText}
              onChange={(e) => {
                setImportText(e.target.value);
                setImportError(null);
              }}
            />

            {importError && (
              <div className="admin-inline-error" style={{ marginTop: 8 }}>
                {importError}
              </div>
            )}

            <div className="tag-row" style={{ marginTop: 10, justifyContent: "flex-end" }}>
              <button
                type="button"
                className="btn btn-sm btn-ghost"
                onClick={() => {
                  setImportOpen(false);
                  setImportError(null);
                }}
              >
                取消
              </button>
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={importBusy || !importText.trim() || !canImportCurrent}
                onClick={() => void handleImportSubmit()}
              >
                {importBusy ? "导入中..." : "确认校验并导入"}
              </button>
            </div>
          </div>
        )}
      </div>

      {loading ? (
        <LoadingRows label="正在加载关注列表" />
      ) : (
        <>
          {/* 1. 已关注机型卡片 */}
          <div className="panel">
            <div className="panel-header">
              <div className="panel-title">
                已关注机型
                <span className="badge badge-neutral mono">{watchedSkuKeys.length} 台</span>
              </div>
            </div>

            {watchedSkuKeys.length === 0 ? (
              recommendations.length > 0 ? (
                <>
                  <p className="watch-hint">热门机型 · 选一个查看走势，再点「关注机型」</p>
                  <div className="watchlist-card-grid">
                    {recommendations.map(sku => (
                      <button className="watchlist-card watch-recommend" key={sku.sku_key}
                        onClick={() => onNavigateSku(sku.vendor, sku.sku_key)}>
                        <strong>{sku.sku_label}</strong>
                        <span>{sku.total_count} 条交易 · 挂单净溢价中位数 {formatCny(sku.median_ask_premium_cny, true)}</span>
                        <b>查看走势 <ArrowRight size={14} /></b>
                      </button>
                    ))}
                  </div>
                </>
              ) : <EmptyState>在价格趋势页关注机型后，可在这里追踪报价。</EmptyState>
            ) : (
              <div className="watchlist-card-grid">
                {watchedSkuKeys.map((sk) => {
                  const info = skuMap.get(sk);
                  return (
                    <div key={sk} className="watchlist-card">
                      <div className="watchlist-card-head">
                        <div>
                          <div className="watchlist-card-title">{info?.sku_label || sk}</div>
                          <div className="watchlist-card-sub mono">
                            {info ? `${info.vendor}${info.region ? ` · ${info.region}` : ""}` : sk}
                          </div>
                        </div>
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm"
                          disabled={busyKey === `sku:${sk}` || !canDeleteCurrent}
                          title={
                            canDeleteCurrent ? "取消关注" : "暂时无法取消关注"
                          }
                          onClick={() => void handleUnwatchSku(sk)}
                        >
                          <Trash2 size={13} />
                        </button>
                      </div>

                      <div className="watchlist-card-metrics sku-metrics">
                        <div>
                          <div className="vendor-metric-label">挂单溢价中位数</div>
                          <div className="vendor-metric-val mono" style={{ color: "var(--accent-cyan)" }}>
                            {formatCny(info?.median_ask_premium_cny, true)}
                          </div>
                        </div>
                        <div>
                          <div className="vendor-metric-label">出 / 收</div>
                          <div className="vendor-metric-val mono">
                            <span style={{ color: "var(--status-ask-text)" }}>{info?.ask_count ?? 0}</span>
                            <span style={{ color: "var(--text-muted)" }}> / </span>
                            <span style={{ color: "var(--status-bid-text)" }}>{info?.bid_count ?? 0}</span>
                          </div>
                        </div>
                        <div>
                          <div className="vendor-metric-label">最新动态</div>
                          <div className="vendor-metric-val mono" style={{ fontSize: 12 }}>
                            {info?.latest_pub_date ? formatShortDate(info.latest_pub_date) : "暂无"}
                          </div>
                        </div>
                      </div>

                      <div className="watch-update">
                        <span>最近两次挂单净溢价变化</span>
                        <strong className={(info?.ask_change_cny ?? 0) > 0 ? "status-text-danger" : (info?.ask_change_cny ?? 0) < 0 ? "status-text-ok" : ""}>
                          {info?.ask_change_cny == null ? "报价不足" : formatCny(info.ask_change_cny, true)}
                        </strong>
                      </div>
                      <div className="tag-row" style={{ marginTop: 10 }}>
                        <button
                          type="button"
                          className="btn btn-sm btn-primary"
                          onClick={() => onNavigateSku(info?.vendor || "ALL", sk)}
                        >
                          看价格趋势 <ArrowRight size={12} />
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* 2. 已关注用户卡片 */}
          <div className="panel">
            <div className="panel-header">
              <div className="panel-title">
                已关注用户
                <span className="badge badge-neutral mono">{watchedUserNames.length} 人</span>
              </div>
              {tradersLoading && (
                <span style={{ fontSize: 12, color: "var(--text-muted)" }}>加载评分中...</span>
              )}
            </div>

            {tradersError && (
              <div className="admin-inline-warn" style={{ marginBottom: 10 }}>
                用户评分加载失败（{tradersError}），不影响下方用户时间线跳转与关注管理。
              </div>
            )}

            {watchedUserNames.length === 0 ? (
              <EmptyState>在倒手雷达榜或查人时间线关注用户后，可在这里查看动态。</EmptyState>
            ) : (
              <div className="watchlist-card-grid">
                {watchedUserNames.map((creator) => {
                  const info = traderMap.get(creator);
                  const trade = info?.latest_trade;
                  return (
                    <div key={creator} className="watchlist-card">
                      <div className="watchlist-card-head">
                        <div>
                          <div className="watchlist-card-title">{creator}</div>
                          <div className="watchlist-card-sub">
                            {info ? (
                              <span className={`badge badge-${info.risk_level}`}>
                                {RISK_LABEL[info.risk_level]}
                              </span>
                            ) : (
                              <span className="badge badge-neutral">当前模式暂无评分</span>
                            )}
                          </div>
                        </div>
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm"
                          disabled={busyKey === `user:${creator}` || !canDeleteCurrent}
                          onClick={() => void handleUnwatchUser(creator)}
                          title={
                            canDeleteCurrent ? "取消关注" : "暂时无法取消关注"
                          }
                        >
                          <Trash2 size={13} />
                        </button>
                      </div>

                      <div className="watchlist-card-metrics">
                        <div>
                          <div className="vendor-metric-label">特征分</div>
                          <div
                            className="vendor-metric-val mono"
                            style={{
                              color: info ? RISK_SCORE_COLOR[info.risk_level] : "var(--text-muted)",
                            }}
                          >
                            {info ? info.score : "—"}
                          </div>
                        </div>
                        <div>
                          <div className="vendor-metric-label">低收高出</div>
                          <div className="vendor-metric-val mono">
                            {info ? `${info.flip_count} 次` : "—"}
                          </div>
                        </div>
                        <div>
                          <div className="vendor-metric-label">30 天收 / 出</div>
                          <div className="vendor-metric-val mono">
                            {info ? `${info.recent_30d_buys} / ${info.recent_30d_sells}` : "—"}
                          </div>
                        </div>
                      </div>

                      <div className="watch-update">
                        <span>最近交易帖</span>
                        <strong>{formatShortDate(trade?.pub_date ?? info?.latest_pub_date)}</strong>
                        {trade && (
                          <span className="watch-activity">
                            {trade.direction === "sell" ? "挂单" : trade.direction === "buy" ? "求购" : "交易"}
                            {" · "}{trade.sku_label}
                            {trade.net_premium_cny != null && ` · 净溢价 ${formatCny(trade.net_premium_cny, true)}`}
                            {trade.trade_status === "closed" && "（已完结）"}
                          </span>
                        )}
                      </div>
                      <div className="tag-row" style={{ marginTop: 10 }}>
                        <button
                          type="button"
                          className="btn btn-sm"
                          onClick={() => onNavigateUser(creator)}
                        >
                          <UserSearch size={13} />
                          查此人时间线
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* 3. 与我相关的预警流 */}
          <div className="panel">
            <div className="panel-header">
              <div className="panel-title">
                <AlertTriangle size={16} color="var(--accent-amber)" />
                关注预警
                <span className="badge badge-neutral mono">{scopedAlerts.length} 条</span>
              </div>
              <span style={{ fontSize: 12, color: "var(--text-muted)" }}>
                从全站前 100 条预警中筛选
              </span>
            </div>

            <div className="segmented" role="group" aria-label="关注预警范围">
              {([["all", "全部"], ["sku", "关注机型"], ["user", "关注用户"]] as const).map(([key, label]) => (
                <button key={key} aria-pressed={alertScope === key} className={alertScope === key ? "active" : ""}
                  onClick={() => setAlertScope(key)}>{label}</button>
              ))}
            </div>
            {scopedAlerts.length === 0 ? (
              <EmptyState>暂无相关预警</EmptyState>
            ) : (
              <div className="alert-list">
                {scopedAlerts.map((item) => (
                  <div key={item.id} className={`alert-item sev-${item.severity}`}>
                    <div className="alert-main">
                      <div className="tag-row">
                        <span className={`badge badge-${item.severity}`}>
                          {SEVERITY_LABELS[item.severity] || item.severity}
                        </span>
                        <span className="badge badge-info">
                          {ALERT_TYPE_LABELS[item.alert_type] || item.alert_type}
                        </span>
                        <span className="mono" style={{ fontSize: 11, color: "var(--text-muted)" }}>
                          {formatShortDate(item.created_at)}
                        </span>
                      </div>
                      <div className="alert-title">{item.title}</div>
                      <div className="alert-summary">{item.summary}</div>
                    </div>
                    <div className="alert-actions">
                      {item.sku_key && (
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm"
                          onClick={() => onNavigateSku("ALL", item.sku_key || undefined)}
                        >
                          看行情
                        </button>
                      )}
                      {item.creator && (
                        <button
                          type="button"
                          className="btn btn-ghost btn-sm"
                          onClick={() => onNavigateUser(item.creator!)}
                        >
                          查此人
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
