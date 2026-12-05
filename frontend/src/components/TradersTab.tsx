import { useEffect, useMemo, useState } from "react";
import { Search, ShieldAlert, Star, UserSearch } from "lucide-react";
import { api, formatCny, isAbortError } from "../api";
import { getTraderTagBadgeClass, RISK_LABEL, RISK_SCORE_COLOR } from "../constants";
import { localPrefs } from "../storage";
import type { DataMode, TraderItem } from "../types";

interface TradersTabProps {
  mode: DataMode;
  publicMode: boolean;
  refreshKey: number;
  onNavigateUser: (creator: string) => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

export function TradersTab({
  mode,
  publicMode,
  refreshKey,
  onNavigateUser,
  onNotify,
}: TradersTabProps) {
  const [traders, setTraders] = useState<TraderItem[]>([]);
  const [watchedUsers, setWatchedUsers] = useState<Set<string>>(() => localPrefs.getWatchedUsers());
  const [onlyWatched, setOnlyWatched] = useState(false);
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(false);
  const [watchBusyCreator, setWatchBusyCreator] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      setLoading(true);
      api
        .getTraders(mode, publicMode ? false : onlyWatched, query, controller.signal)
        .then((res) => {
          setTraders(res.items);
        })
        .catch((err) => {
          if (isAbortError(err)) return;
          onNotify(err instanceof Error ? err.message : "加载倒手特征雷达榜失败", true);
        })
        .finally(() => {
          if (!controller.signal.aborted) {
            setLoading(false);
          }
        });
    }, 180);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [mode, publicMode, onlyWatched, query, refreshKey, onNotify]);

  const visibleTraders = useMemo(() => {
    const list = publicMode
      ? traders.map((t) => ({
          ...t,
          is_watched: watchedUsers.has(t.creator),
        }))
      : traders;
    return onlyWatched ? list.filter((t) => t.is_watched) : list;
  }, [traders, watchedUsers, publicMode, onlyWatched]);

  const toggleWatch = async (item: TraderItem) => {
    if (watchBusyCreator === item.creator) return;

    if (publicMode) {
      const nextWatched = localPrefs.toggleWatchedUser(item.creator);
      setWatchedUsers(localPrefs.getWatchedUsers());
      onNotify(nextWatched ? `已关注用户 ${item.creator}` : `已取消关注用户 ${item.creator}`);
      return;
    }

    const nextWatched = !item.is_watched;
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
          <ShieldAlert size={16} color="#ef4444" />
          倒手特征人物雷达榜
          <span className="badge badge-neutral mono">{visibleTraders.length} 人</span>
        </div>

        <div className="filter-row">
          <div style={{ position: "relative" }}>
            <Search
              size={14}
              style={{
                position: "absolute",
                left: 10,
                top: "50%",
                transform: "translateY(-50%)",
                color: "var(--text-muted)",
              }}
            />
            <input
              className="text-input"
              style={{ paddingLeft: 30, width: 220 }}
              placeholder="按用户名筛选..."
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>

          <button
            className={`btn btn-sm ${onlyWatched ? "btn-primary" : ""}`}
            onClick={() => setOnlyWatched((v) => !v)}
          >
            <Star size={13} fill={onlyWatched ? "#38bdf8" : "none"} />
            只看已关注
          </button>
        </div>
      </div>

      {loading ? (
        <div className="empty-state">加载倒手特征评分榜中...</div>
      ) : visibleTraders.length === 0 ? (
        <div className="empty-state">
          {onlyWatched
            ? publicMode
              ? "当前浏览器尚未关注任何用户。"
              : "暂无已关注的用户。"
            : "当前数据模式下暂无 VPS 交易人物记录。"}
        </div>
      ) : (
        <div className="table-wrap">
          <table className="data-table">
            <thead>
              <tr>
                <th>#</th>
                <th>用户名</th>
                <th>倒手特征分</th>
                <th>低收高出 / 估差</th>
                <th>交易帖占比</th>
                <th>近 30 天 收 / 出</th>
                <th>溢价偏离</th>
                <th>行为特征标签</th>
                <th>操作</th>
              </tr>
            </thead>
            <tbody>
              {visibleTraders.map((t, idx) => (
                <tr key={t.creator}>
                  <td className="mono" style={{ color: "var(--text-muted)" }}>
                    {idx + 1}
                  </td>
                  <td>
                    <button className="link-btn" onClick={() => onNavigateUser(t.creator)}>
                      {t.creator}
                    </button>
                    {t.top_vendors.length > 0 && (
                      <div style={{ fontSize: 11, color: "var(--text-muted)" }}>
                        主攻：{t.top_vendors.join(" · ")}
                      </div>
                    )}
                  </td>
                  <td>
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
                  <td className="mono">
                    {t.flip_count > 0 ? (
                      <div>
                        <span style={{ color: "#fca5a5", fontWeight: 700 }}>{t.flip_count} 次</span>
                        <span style={{ color: "var(--text-muted)", marginLeft: 6 }}>
                          +{formatCny(t.est_profit_cny)}
                        </span>
                      </div>
                    ) : (
                      <span style={{ color: "var(--text-muted)" }}>0 次</span>
                    )}
                  </td>
                  <td className="mono">
                    {Math.round(t.trade_ratio * 100)}%
                    <span style={{ color: "var(--text-muted)", fontSize: 11, marginLeft: 5 }}>
                      ({t.vps_trade_posts}/{t.total_posts})
                    </span>
                  </td>
                  <td className="mono">
                    <span style={{ color: "#6ee7b7" }}>{t.recent_30d_buys}</span>
                    <span style={{ color: "var(--text-muted)" }}> / </span>
                    <span style={{ color: "#fda4af" }}>{t.recent_30d_sells}</span>
                  </td>
                  <td
                    className="mono"
                    style={{
                      color:
                        t.avg_premium_deviation >= 40
                          ? "#f87171"
                          : t.avg_premium_deviation <= -20
                          ? "#34d399"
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
                        onClick={() => void toggleWatch(t)}
                        disabled={watchBusyCreator === t.creator}
                        title={
                          t.is_watched
                            ? "取消关注"
                            : publicMode
                            ? "加入关注（本地保存）"
                            : "加入关注"
                        }
                      >
                        <Star
                          size={13}
                          fill={t.is_watched ? "#f59e0b" : "none"}
                          color={t.is_watched ? "#f59e0b" : "currentColor"}
                        />
                      </button>
                      <button className="btn btn-primary btn-sm" onClick={() => onNavigateUser(t.creator)}>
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
      )}
    </div>
  );
}
