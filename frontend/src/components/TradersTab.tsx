import { LoadingRows, EmptyState } from "./PageFeedback";
import { useEffect, useMemo, useState } from "react";
import { ChevronLeft, ChevronRight, Search, ShieldAlert, Star, UserSearch } from "lucide-react";
import { api, formatCny, isAbortError, queryTradersByCreatorsBatched } from "../api";
import { getTraderTagBadgeClass, RISK_LABEL, RISK_SCORE_COLOR } from "../constants";
import { localPrefs } from "../storage";
import type {
  DataMode,
  TraderItem,
  TraderRiskFilter,
  TraderSortKey,
  WatchlistCapability,
} from "../types";

interface TradersTabProps {
  mode: DataMode;
  publicMode: boolean;
  watchlistCap?: WatchlistCapability;
  refreshKey: number;
  prefsVersion?: number;
  onWatchChanged?: () => void;
  onNavigateUser: (creator: string) => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

const DEFAULT_PAGE_SIZE = 20;

function sortTraderItems(items: TraderItem[], sortKey: TraderSortKey): TraderItem[] {
  const list = [...items];
  list.sort((a, b) => {
    if (sortKey === "flip_desc") {
      if (b.flip_count !== a.flip_count) return b.flip_count - a.flip_count;
      if (b.est_profit_cny !== a.est_profit_cny) return b.est_profit_cny - a.est_profit_cny;
    } else if (sortKey === "sells_desc") {
      if (b.recent_30d_sells !== a.recent_30d_sells) return b.recent_30d_sells - a.recent_30d_sells;
    } else if (sortKey === "premium_desc") {
      if (b.avg_premium_deviation !== a.avg_premium_deviation) {
        return b.avg_premium_deviation - a.avg_premium_deviation;
      }
    } else if (sortKey === "active_desc") {
      const aMs = a.latest_pub_date ? Date.parse(a.latest_pub_date) : NaN;
      const bMs = b.latest_pub_date ? Date.parse(b.latest_pub_date) : NaN;
      const aValid = Number.isFinite(aMs);
      const bValid = Number.isFinite(bMs);
      if (aValid && bValid && bMs !== aMs) return bMs - aMs;
      if (aValid !== bValid) return bValid ? 1 : -1;
    }
    if (b.score !== a.score) return b.score - a.score;
    if (b.flip_count !== a.flip_count) return b.flip_count - a.flip_count;
    return a.creator.localeCompare(b.creator);
  });
  return list;
}

export function TradersTab({
  mode,
  publicMode,
  watchlistCap,
  refreshKey,
  prefsVersion = 0,
  onWatchChanged,
  onNavigateUser,
  onNotify,
}: TradersTabProps) {
  const effectiveWatchlistCap: WatchlistCapability = watchlistCap ?? {
    readable: true,
    can_create: !publicMode,
    can_import: !publicMode,
    can_delete: !publicMode,
    use_server_storage: !publicMode,
  };
  const useLocalWatchlist = !effectiveWatchlistCap.use_server_storage;

  const [traders, setTraders] = useState<TraderItem[]>([]);
  const [total, setTotal] = useState(0);
  const [totalPages, setTotalPages] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(DEFAULT_PAGE_SIZE);
  const [watchedUsers, setWatchedUsers] = useState<Set<string>>(() => localPrefs.getWatchedUsers());

  useEffect(() => {
    setWatchedUsers(localPrefs.getWatchedUsers());
  }, [prefsVersion]);

  const [onlyWatched, setOnlyWatched] = useState(false);
  const [riskFilter, setRiskFilter] = useState<TraderRiskFilter>("all");
  const [sortKey, setSortKey] = useState<TraderSortKey>("score_desc");
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [watchBusyCreator, setWatchBusyCreator] = useState<string | null>(null);

  const watchedCreatorList = useMemo(() => Array.from(watchedUsers), [watchedUsers]);
  const watchedCreatorsKey = useMemo(() => watchedCreatorList.join("\u0000"), [watchedCreatorList]);

  useEffect(() => {
    setPage(1);
  }, [mode, useLocalWatchlist, onlyWatched, riskFilter, sortKey, query, pageSize]);

  useEffect(() => {
    // 本地存储模式勾选「只看已关注」但尚未关注任何人时，跳过无意义网络请求
    if (useLocalWatchlist && onlyWatched && watchedCreatorList.length === 0) {
      setTraders([]);
      setTotal(0);
      setTotalPages(0);
      setLoading(false);
      return;
    }

    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      setLoading(true);
      const run = async () => {
        try {
          if (useLocalWatchlist && onlyWatched) {
            // 公开模式关注列表复用统一分批工具（<=50人 且 query<=1800字节），单批失败保留成功批次结果
            const batched = await queryTradersByCreatorsBatched(
              {
                mode,
                only_watched: false,
                q: query,
                risk_level: riskFilter,
                sort: sortKey,
                creators: watchedCreatorList,
              },
              controller.signal
            );
            if (controller.signal.aborted) return;
            const sorted = sortTraderItems(batched.items, sortKey);
            const nextTotal = sorted.length;
            const nextTotalPages = nextTotal > 0 ? Math.ceil(nextTotal / pageSize) : 0;
            const safePage = nextTotalPages > 0 ? Math.min(page, nextTotalPages) : 1;
            const start = (safePage - 1) * pageSize;
            setTraders(sorted.slice(start, start + pageSize));
            setTotal(nextTotal);
            setTotalPages(nextTotalPages);
            if (batched.failedBatches > 0) {
              onNotify(
                batched.items.length > 0
                  ? `部分关注用户评分加载失败（${batched.failedBatches}/${batched.totalBatches} 批），已展示其余成功数据`
                  : batched.firstError || "加载倒手雷达榜失败",
                true
              );
            }
            return;
          }

          const res = await api.queryTraders(
            {
              mode,
              only_watched: onlyWatched,
              q: query,
              risk_level: riskFilter,
              sort: sortKey,
              page,
              page_size: pageSize,
            },
            controller.signal
          );
          if (controller.signal.aborted) return;
          setTraders(res.items || []);
          setTotal(res.total ?? (res.items || []).length);
          setTotalPages(res.total_pages ?? 0);
        } catch (err) {
          if (isAbortError(err)) return;
          onNotify(err instanceof Error ? err.message : "加载倒手雷达榜失败", true);
        } finally {
          if (!controller.signal.aborted) {
            setLoading(false);
          }
        }
      };
      void run();
    }, 180);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [
    mode,
    useLocalWatchlist,
    onlyWatched,
    riskFilter,
    sortKey,
    query,
    page,
    pageSize,
    watchedCreatorsKey,
    refreshKey,
    onNotify,
  ]);

  const visibleTraders = useMemo(() => {
    if (!useLocalWatchlist) return traders;
    return traders.map((t) => ({
      ...t,
      is_watched: watchedUsers.has(t.creator),
    }));
  }, [traders, watchedUsers, useLocalWatchlist]);

  const toggleWatch = async (item: TraderItem) => {
    if (watchBusyCreator === item.creator) return;

    if (useLocalWatchlist) {
      try {
        const nextWatched = localPrefs.toggleWatchedUser(item.creator);
        setWatchedUsers(localPrefs.getWatchedUsers());
        onWatchChanged?.();
        onNotify(nextWatched ? `已关注用户 ${item.creator}` : `已取消关注用户 ${item.creator}`);
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "保存用户关注状态失败，请检查浏览器存储权限", true);
      }
      return;
    }

    const nextWatched = !item.is_watched;
    if (nextWatched && !effectiveWatchlistCap.can_create) {
      onNotify("暂时无法添加关注", true);
      return;
    }
    if (!nextWatched && !effectiveWatchlistCap.can_delete) {
      onNotify("暂时无法取消关注", true);
      return;
    }
    setWatchBusyCreator(item.creator);
    try {
      if (nextWatched) {
        await api.addWatch("user", item.creator, `特征分 ${item.score}`);
      } else {
        await api.removeWatch("user", item.creator);
      }
      setTraders((prev) =>
        prev.map((t) => (t.creator === item.creator ? { ...t, is_watched: nextWatched } : t))
      );
      onWatchChanged?.();
      onNotify(nextWatched ? `已关注用户 ${item.creator}` : `已取消关注用户 ${item.creator}`);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "更新用户关注状态失败", true);
    } finally {
      setWatchBusyCreator(null);
    }
  };

  return (
    <div className="panel">
      <div className="panel-header">
        <div className="panel-title">
          <ShieldAlert size={16} color="var(--accent-rose)" />
          倒手雷达榜
          <span className="badge badge-neutral mono">{total} 人</span>
        </div>

        <div className="filter-row traders-filter-row">
          <div className="traders-search-wrap">
            <Search size={14} className="traders-search-icon" />
            <input
              className="text-input traders-search-input"
              placeholder="按用户名筛选..."
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>

          <select
            className="select-input"
            value={riskFilter}
            onChange={(e) => setRiskFilter(e.target.value as TraderRiskFilter)}
            aria-label="按风险等级筛选"
          >
            <option value="all">全部风险等级</option>
            <option value="high">高特征关注</option>
            <option value="medium">中特征关注</option>
            <option value="low">常规活跃</option>
          </select>

          <select
            className="select-input"
            value={sortKey}
            onChange={(e) => setSortKey(e.target.value as TraderSortKey)}
            aria-label="排序维度"
          >
            <option value="score_desc">按特征分降序</option>
            <option value="flip_desc">按低收高出次数降序</option>
            <option value="sells_desc">按近 30 天出货量降序</option>
            <option value="premium_desc">按溢价偏离降序</option>
            <option value="active_desc">按最近活跃降序</option>
          </select>

          <button
            className={`btn btn-sm ${onlyWatched ? "btn-primary" : ""}`}
            onClick={() => setOnlyWatched((v) => !v)}
          >
            <Star size={13} fill={onlyWatched ? "var(--accent-cyan)" : "none"} />
            只看已关注
          </button>
        </div>
      </div>

      {loading ? (
        <LoadingRows label="正在加载榜单" />
      ) : visibleTraders.length === 0 ? (
        <EmptyState>
          {onlyWatched
            ? useLocalWatchlist
              ? "当前浏览器尚未关注任何用户。"
              : "暂无已关注的用户。"
            : "暂无符合条件的用户。"}
        </EmptyState>
      ) : (
        <>
          <div className="table-wrap">
            <table className="data-table trader-cards">
              <thead>
                <tr>
                  <th>#</th>
                  <th>用户名</th>
                  <th>倒手特征分</th>
                  <th>低收高出 / 估差</th>
                  <th>交易帖占比</th>
                  <th>近 30 天 收 / 出</th>
                  <th>溢价偏离</th>
                  <th>交易标签</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                {visibleTraders.map((t, idx) => (
                  <tr key={t.creator}>
                    <td className="mono" style={{ color: "var(--text-muted)" }}>
                      {(page - 1) * pageSize + idx + 1}
                    </td>
                    <td>
                      <button className="link-btn" onClick={() => onNavigateUser(t.creator)}>
                        {t.creator}
                      </button>
                      {t.top_vendors.length > 0 && (
                        <div style={{ fontSize: 11, color: "var(--text-muted)" }}>
                          常见商家：{t.top_vendors.join(" · ")}
                        </div>
                      )}
                    </td>
                    <td data-label="特征分">
                      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
                        <span
                          className="mono"
                          style={{
                            fontSize: 16,
                            fontWeight: 800,
                            color: RISK_SCORE_COLOR[t.risk_level],
                          }}
                        >
                          {t.score}
                        </span>
                        <span className={`badge badge-${t.risk_level}`}>{RISK_LABEL[t.risk_level]}</span>
                      </div>
                    </td>
                    <td data-label="低买高卖 / 估差" className="mono">
                      {t.flip_count > 0 ? (
                        <div>
                          <span style={{ color: "var(--status-danger-text)", fontWeight: 700 }}>
                            {t.flip_count} 次
                          </span>
                          <span style={{ color: "var(--text-muted)", marginLeft: 6 }}>
                            {formatCny(t.est_profit_cny, true)}
                          </span>
                        </div>
                      ) : (
                        <span style={{ color: "var(--text-muted)" }}>0 次</span>
                      )}
                    </td>
                    <td data-label="交易帖占比" className="mono">
                      {Math.round(t.trade_ratio * 100)}%
                      <span style={{ color: "var(--text-muted)", fontSize: 11, marginLeft: 5 }}>
                        ({t.vps_trade_posts}/{t.total_posts})
                      </span>
                    </td>
                    <td data-label="近 30 天收 / 出" className="mono">
                      <span style={{ color: "var(--status-bid-text)" }}>{t.recent_30d_buys}</span>
                      <span style={{ color: "var(--text-muted)" }}> / </span>
                      <span style={{ color: "var(--status-ask-text)" }}>{t.recent_30d_sells}</span>
                    </td>
                    <td data-label="溢价偏离"
                      className="mono"
                      style={{
                        color:
                          t.avg_premium_deviation >= 40
                            ? "var(--status-danger-text)"
                            : t.avg_premium_deviation <= -20
                              ? "var(--status-ok-text)"
                              : "var(--text-secondary)",
                      }}
                    >
                      {formatCny(t.avg_premium_deviation, true)}
                    </td>
                    <td>
                      <div className="tag-row">
                        {t.tags.map((tag) => (
                          <span key={tag} className={`badge ${getTraderTagBadgeClass(tag)}`}>
                            {tag}
                          </span>
                        ))}
                      </div>
                    </td>
                    <td>
                      <div style={{ display: "flex", gap: 6 }}>
                        <button
                          className="btn btn-sm"
                          aria-label={t.is_watched ? "取消关注" : "关注用户"}
                          onClick={() => void toggleWatch(t)}
                          disabled={
                            watchBusyCreator === t.creator ||
                            (!useLocalWatchlist &&
                              (t.is_watched
                                ? !effectiveWatchlistCap.can_delete
                                : !effectiveWatchlistCap.can_create))
                          }
                          title={
                            !useLocalWatchlist &&
                            (t.is_watched
                              ? !effectiveWatchlistCap.can_delete
                              : !effectiveWatchlistCap.can_create)
                              ? t.is_watched
                                ? "暂时无法取消关注"
                                : "暂时无法添加关注"
                              : t.is_watched
                                ? "取消关注"
                                : useLocalWatchlist
                                  ? "加入关注（本地保存）"
                                  : "加入关注"
                          }
                        >
                          <Star
                            size={13}
                            fill={t.is_watched ? "var(--accent-amber)" : "none"}
                            color={t.is_watched ? "var(--accent-amber)" : "currentColor"}
                          />
                        </button>
                        <button
                          className="btn btn-primary btn-sm"
                          onClick={() => onNavigateUser(t.creator)}
                        >
                          <UserSearch size={13} />
                          时间线
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          {/* 服务端分页栏 */}
          <div className="pagination-bar">
            <div className="pagination-info mono">
              共 {total} 位人物 · 第 {page} / {Math.max(1, totalPages)} 页
            </div>
            <div className="pagination-actions">
              <select
                className="select-input"
                value={pageSize}
                onChange={(e) => setPageSize(Number(e.target.value))}
                aria-label="每页条数"
              >
                <option value={20}>20 条/页</option>
                <option value={30}>30 条/页</option>
                <option value={50}>50 条/页</option>
              </select>
              <button
                className="btn btn-sm"
                disabled={page <= 1}
                onClick={() => setPage((p) => Math.max(1, p - 1))}
              >
                <ChevronLeft size={14} />
                上一页
              </button>
              <button
                className="btn btn-sm"
                disabled={totalPages === 0 || page >= totalPages}
                onClick={() => setPage((p) => p + 1)}
              >
                下一页
                <ChevronRight size={14} />
              </button>
            </div>
          </div>
        </>
      )}
    </div>
  );
}
