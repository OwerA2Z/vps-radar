import { SavedPosts } from "./SavedPosts";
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

// 同一帖改价或修正方向不算新帖，旧帖被删除也不能抵消新增。
export function newPosts(previous: string[] | undefined, rows: [string, string][]) {
  const seen = new Set(previous);
  let asks = 0, bids = 0;
  if (previous) for (const [id, direction] of rows) {
    if (seen.has(id)) continue;
    seen.add(id);
    if (direction === "sell") asks++;
    if (direction === "buy") bids++;
  }
  return { asks, bids };
}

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
        const serverWatch = useLocalWatchlist ? null : await api.getWatchlist({
          minRevision: serviceRevision > 0 ? serviceRevision : undefined,
          signal: controller.signal,
        });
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
  const [userRetry, retryUsers] = useState(0);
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
  }, [mode, watchedUsersKey, refreshKey, userRetry]);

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

  // 浏览器本地规则按数据模式隔离，不写入共享关注列表。
  const watchKey = "radar.watch." + mode + (useLocalWatchlist ? ".local" : ".server");
  // 分组属于浏览器个人偏好，按模式和关注来源隔离，不修改共享关注列表。
  const [groups, setGroups] = useState<Record<string, string>>(() => {
    try {
      const saved = JSON.parse(localStorage.getItem(watchKey + ".groups") || "{}");
      return Object.fromEntries(Object.entries(saved).filter(([, v]) => typeof v === "string" && v.trim())) as Record<string, string>;
    } catch { return {}; }
  });
  const [group, setGroup] = useState("");
  const groupNames = Array.from(new Set(["准备入手", "长期观察", "已持有", ...Object.values(groups)]));
  const visibleSkus = watchedSkuKeys.filter(sk => !group || groups["sku:" + sk] === group);
  const visibleUsers = watchedUserNames.filter(name => !group || groups["user:" + name] === group);

  const [batch, setBatch] = useState<string[]>([]);
  const [editingGroups, setEditingGroups] = useState(false);
  function saveGroups(next: Record<string, string>) {
    try {
      localStorage.setItem(watchKey + ".groups", JSON.stringify(next));
      setGroups(next);
      if (group && !Object.values(next).includes(group)) setGroup("");
      return true;
    } catch {
      onNotify("浏览器未能保存分组，请检查存储权限", true);
      return false;
    }
  }
  function moveGroups(ids: string[], value: string) {
    const name = value === ":new:" ? window.prompt("分组名称（最多 20 字）")?.trim() : value;
    if (name == null || (value === ":new:" && !name)) return;
    if (name.length > 20 || name === ":new:" || name === ":select:") return onNotify("请输入有效的分组名称，最多 20 字", true);
    const next = { ...groups };
    for (const id of ids) {
      if (name) next[id] = name;
      else delete next[id];
    }
    if (saveGroups(next)) {
      setBatch([]);
      setEditingGroups(false);
    }
  }
  function groupPicker(id: string) {
    if (editingGroups) return <label className="watch-group">
      <input type="checkbox" checked={batch.includes(id)} onChange={e =>
        setBatch(e.target.checked ? [...batch, id] : batch.filter(key => key !== id))} /> 选中移组
    </label>;
    return <label className="watch-group">分组
      <select className="select-input" aria-label={id + " 分组"} value={groups[id] || ""}
        onChange={e => moveGroups([id], e.target.value)}>
        <option value="">未分组</option>
        {groupNames.map(name => <option key={name}>{name}</option>)}
        <option value=":new:">＋ 自定义分组</option>
      </select>
    </label>;
  }
  const [targets, setTargets] = useState<Record<string, number>>(() => {
    try {
      const saved = JSON.parse(localStorage.getItem(watchKey + ".prices") || "{}");
      return Object.fromEntries(Object.entries(saved).filter(([, n]) => Number.isFinite(n))) as Record<string, number>;
    } catch { return {}; }
  });
  const [editing, setEditing] = useState("");
  function savePrice(sku: string, price?: number) {
    const next = { ...targets };
    if (price === undefined) delete next[sku];
    else if (Number.isFinite(price)) next[sku] = price;
    else return;
    try {
      localStorage.setItem(watchKey + ".prices", JSON.stringify(next));
      setTargets(next);
      setEditing("");
      onNotify(price == null ? "已关闭提醒" : "已保存到本浏览器");
    } catch { onNotify("无法保存，请检查浏览器存储权限", true); }
  }

  const [selected, setSelected] = useState<string[]>([]);
  const compared = selected.filter(key => watchedSkuKeys.includes(key));
  const [offset, setOffset] = useState(0);
  const [total, setTotal] = useState(0);
  const [alertState, setAlertState] = useState("");
  const [skuState, setSkuState] = useState("");
  const [skuRetry, retrySku] = useState(0);
  const [alertRetry, retryAlerts] = useState(0);

  // 行情失败不阻塞关注列表、用户评分或预警。
  useEffect(() => {
    const c = new AbortController();
    setAllSkus([]);
    setSkuState("加载行情中…");
    api.getSkus(mode, "ALL", c.signal).then(res => {
      if (!c.signal.aborted) { setAllSkus(res.items); setSkuState(""); }
    }).catch(() => { if (!c.signal.aborted) setSkuState("行情加载失败"); });
    return () => c.abort();
  }, [mode, refreshKey, skuRetry]);

  useEffect(() => setOffset(0), [watchedSkuKeys, watchedUserNames, mode]);
  useEffect(() => {
    const c = new AbortController();
    setAllAlerts([]);
    setTotal(0);
    if (!loadedStorage) return;
    const skus = alertScope === "user" ? [] : watchedSkuKeys;
    const users = alertScope === "sku" ? [] : watchedUserNames;
    if (!skus.length && !users.length) { setAlertState(""); return; }
    setAlertState("加载预警中…");
    api.matchingAlerts(mode, skus, users, offset, c.signal).then(res => {
      if (c.signal.aborted) return;
      setAllAlerts(res.items);
      setTotal(res.total);
      setAlertState("");
      if (offset && offset >= res.total) setOffset(0);
    }).catch(() => { if (!c.signal.aborted) setAlertState("预警加载失败"); });
    return () => c.abort();
  }, [loadedStorage, mode, watchedSkuKeys, watchedUserNames, offset, alertScope, alertRetry]);

  // 保留进入页面时的基线，组件重绘或轮询不会提前清空本次变化。
  type Visit = Record<string, {ids: string[]; low: number | null}>;
  const [activity, setActivity] = useState<Record<string, [string, string][]> | null>(null);
  const [activityError, setActivityError] = useState(false);
  const [activityRetry, retryActivity] = useState(0);
  const [storageError, setStorageError] = useState(false);
  useEffect(() => {
    setActivity(null);
    setActivityError(false);
    if (!loadedStorage || !watchedSkuKeys.length) return;
    const c = new AbortController();
    api.watchActivity(mode, watchedSkuKeys, c.signal).then(res => {
      if (!c.signal.aborted) setActivity(res.items);
    }).catch(() => { if (!c.signal.aborted) setActivityError(true); });
    return () => c.abort();
  }, [mode, watchedSkuKeys, loadedStorage, refreshKey, activityRetry]);
  const previous = useMemo<Visit>(() => {
    try { return JSON.parse(localStorage.getItem(watchKey + ".visit.v2") || "{}") ?? {}; }
    catch { return {}; }
  }, [watchKey]);
  const observed = useMemo(() => watchedSkuKeys.flatMap(sk => {
    const s = skuMap.get(sk);
    if (!s) return [];
    const old = previous[sk];
    const fresh = newPosts(old?.ids, activity?.[sk] ?? []);
    const low = s.active_low;
    return [{
      ...s,
      hit: low != null && low <= targets[sk],
      drop: low != null && old?.low != null && low < old.low,
      ...fresh,
    }];
  }), [watchedSkuKeys, skuMap, previous, targets, activity]);
  useEffect(() => {
    // 两个请求均成功后才提交快照；空机型也存下基线，便于识别第一条新帖。
    if (!loadedStorage || skuState || !activity || !watchedSkuKeys.length) return;
    const visit: Visit = {};
    for (const sk of watchedSkuKeys) {
      if (!Array.isArray(activity[sk])) return;
      visit[sk] = {ids: activity[sk].map(([id]) => id), low: skuMap.get(sk)?.active_low ?? null};
    }
    try {
      localStorage.setItem(watchKey + ".visit.v2", JSON.stringify(visit));
      setStorageError(false);
    } catch { setStorageError(true); }
  }, [activity, watchedSkuKeys, loadedStorage, skuState, watchKey, skuMap]);
  const hits = observed.filter(s => s.hit);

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
      groups,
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

    // 服务端只接收关注对象；成功后再将分组应用到当前浏览器。
    const importedGroups = parsed.groups;
    const applyGroups = () => {
      setBatch([]); setEditingGroups(false); setGroup("");
      return !importedGroups || saveGroups(importMode === "replace" ? importedGroups : {...groups, ...importedGroups});
    };
    if (useLocalWatchlist) {
      try {
        const updated = importLocalPrefs(parsed, importMode);
        setWatchedSkuKeys(Array.from(updated.skus));
        setWatchedUserNames(Array.from(updated.users));
        const savedGroups = applyGroups();
        setImportOpen(false);
        setImportText("");
        onPrefsChanged();
        if (!savedGroups) return;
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
      if (!applyGroups()) return;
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
              {watchedSkuKeys.length} 机型 · {watchedUserNames.length} 用户
            </span>
          </div>

          <div className="tag-row">
            {watchedSkuKeys.length >= 2 && (
              <button
                type="button"
                className="btn btn-sm btn-primary"
                disabled={compared.length < 2} onClick={() => onCompareSkus(compared)}
              >
                <GitCompare size={13} />
                勾选对比（{compared.length}/4）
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
      ) : !loadedStorage ? (
        <button className="btn" onClick={() => setReloadTick(t => t + 1)}>关注加载失败，重试</button>
      ) : (
        <>
          <SavedPosts key={mode} mode={mode} refreshKey={refreshKey}/>
          {skuState && <p>{skuState} {skuState.endsWith("失败") && <button className="btn" onClick={() => retrySku(t => t + 1)}>重试</button>}</p>}
          {observed.length > 0 && <section className="panel">
            <div className="quote-head">
              <strong>关注动态</strong>
              <span className="badge badge-info">{hits.length} 款已到价</span>
            </div>
            {storageError && <p>浏览器无法保存本次记录，下次仍会与旧记录比较。</p>}
            {activityError ? <button className="btn" onClick={() => retryActivity(t => t + 1)}>动态加载失败，重试</button>
              : !activity ? <p>正在检查新帖…</p> : observed.some(s => previous[s.sku_key]) ? (
              <div className="quote-grid">
                <span>新增挂单<b>{observed.reduce((n, s) => n + s.asks, 0)} 条</b></span>
                <span>新增求购<b>{observed.reduce((n, s) => n + s.bids, 0)} 条</b></span>
                <span>最低价下降<b>{observed.filter(s => s.drop).length} 款</b></span>
              </div>
            ) : <p>下次访问时显示挂单、求购和价格变化。</p>}
            {hits.map(s => <button key={s.sku_key} className="quick-row" onClick={() => onNavigateSku(s.vendor, s.sku_key)}>
              {s.sku_label}<strong className="status-text-ok">{formatCny(s.active_low, true)} →</strong>
            </button>)}
            <small>与上次访问本页相比 · 本地到价仅打开或刷新时检查。离线推送需管理员在通知订阅中另设净溢价上限。</small>
          </section>}
          <div className="watch-group">
            <select className="select-input" aria-label="筛选关注分组" value={group} onChange={e => { setGroup(e.target.value); setBatch([]); }}>
              <option value="">全部分组</option>
              {groupNames.map(name => <option key={name}>{name}</option>)}
            </select>
            {group && !editingGroups && <button className="btn btn-sm" onClick={() =>
              moveGroups(Object.keys(groups).filter(id => groups[id] === group), ":new:")}>重命名分组</button>}
            <button className="btn btn-sm" onClick={() => { setBatch([]); setEditingGroups(!editingGroups); }}>
              {editingGroups ? "取消移组" : "批量移组"}
            </button>
            {editingGroups && <select className="select-input" aria-label="批量移动至" disabled={!batch.length}
              value=":select:" onChange={e => moveGroups(batch, e.target.value)}>
              <option value=":select:" disabled>移动 {batch.length} 项至…</option>
              <option value="">未分组</option>
              {groupNames.map(name => <option key={name}>{name}</option>)}
              <option value=":new:">＋ 自定义分组</option>
            </select>}
            <span>分组仅保存在此浏览器，可随关注导出</span>
          </div>
          {/* 1. 已关注机型卡片 */}
          <div className="panel">
            <div className="panel-header">
              <div className="panel-title">
                已关注机型
                <span className="badge badge-neutral mono">{visibleSkus.length} 台</span>
              </div>
            </div>

            {group && !visibleSkus.length ? <EmptyState>此分组暂无机型</EmptyState> : watchedSkuKeys.length === 0 ? (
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
                {visibleSkus.map((sk) => {
                  const info = skuMap.get(sk);
                  return (
                    <div key={sk} className="watchlist-card">
                      {watchedSkuKeys.length > 1 && <label className="compare-check">
                        <input type="checkbox" checked={compared.includes(sk)}
                          disabled={!compared.includes(sk) && compared.length >= 4}
                          onChange={e => setSelected(e.target.checked ? [...compared, sk] : compared.filter(k => k !== sk))} />
                        加入对比
                      </label>}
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

                      {groupPicker("sku:" + sk)}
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
                      <div className="watch-update">
                        <span>近 30 天最低在售净溢价</span>
                        <strong>{formatCny(info?.active_low, true)}</strong>
                      </div>
                      {editing === sk && <form className="price-rule" onSubmit={e => {
                        e.preventDefault();
                        savePrice(sk, Number(new FormData(e.currentTarget).get("target")));
                      }}>
                        <label>净溢价不高于（元）
                          <input autoFocus type="number" step="0.01" name="target" required
                            defaultValue={targets[sk] ?? info?.active_low ?? ""} />
                        </label>
                        <button className="btn btn-sm btn-primary">保存</button>
                        {targets[sk] != null && <button type="button" className="btn btn-sm" onClick={() => savePrice(sk)}>删除提醒</button>}
                      </form>}
                      <div className="tag-row" style={{ marginTop: 10 }}>
                        <button className="btn btn-sm" onClick={() => setEditing(editing === sk ? "" : sk)}>
                          {editing === sk ? "取消" : targets[sk] != null ? "提醒 ≤ " + formatCny(targets[sk]) : "设置到价提醒"}
                        </button>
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
                <span className="badge badge-neutral mono">{visibleUsers.length} 人</span>
              </div>
              {tradersLoading && (
                <span style={{ fontSize: 12, color: "var(--text-muted)" }}>加载评分中...</span>
              )}
            </div>

            {tradersError && (
              <div className="admin-inline-warn" style={{ marginBottom: 10 }}>
                {tradersError} <button className="btn btn-sm" onClick={() => retryUsers(t => t + 1)}>重试</button>
              </div>
            )}

            {group && !visibleUsers.length ? <EmptyState>此分组暂无用户</EmptyState> : watchedUserNames.length === 0 ? (
              <EmptyState>在倒手雷达榜或查人时间线关注用户后，可在这里查看动态。</EmptyState>
            ) : (
              <div className="watchlist-card-grid">
                {visibleUsers.map((creator) => {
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

                      {groupPicker("user:" + creator)}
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
                <span className="badge badge-neutral mono">{total} 条</span>
              </div>
              <span style={{ fontSize: 12, color: "var(--text-muted)" }}>
                {total > 10 && <>
                  <button className="btn btn-sm" disabled={!offset} onClick={() => setOffset(offset - 10)}>上一页</button>
                  {offset / 10 + 1} / {Math.ceil(total / 10)}
                  <button className="btn btn-sm" disabled={offset + 10 >= total} onClick={() => setOffset(offset + 10)}>下一页</button>
                </>}
              </span>
            </div>

            <div className="segmented" role="group" aria-label="关注预警范围">
              {([["all", "全部"], ["sku", "关注机型"], ["user", "关注用户"]] as const).map(([key, label]) => (
                <button key={key} aria-pressed={alertScope === key} className={alertScope === key ? "active" : ""}
                  onClick={() => { setOffset(0); setAlertScope(key); }}>{label}</button>
              ))}
            </div>
            {alertState ? <p>{alertState} {alertState.endsWith("失败") && <button className="btn" onClick={() => retryAlerts(t => t + 1)}>重试</button>}</p> : allAlerts.length === 0 ? (
              <EmptyState>暂无相关预警</EmptyState>
            ) : (
              <div className="alert-list">
                {allAlerts.map((item) => (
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
