import { LoadingRows, EmptyState } from "./PageFeedback";
import { useEffect, useMemo, useRef, useState } from "react";
import { ArrowRight, ExternalLink, Repeat, Search, Star, User } from "lucide-react";
import { api, formatCny, formatDateTime, formatShortDate, isAbortError, priceModeLabel } from "../api";
import { getTraderTagBadgeClass, RISK_LABEL } from "../constants";
import { localPrefs } from "../storage";
import { getChartThemePalette, type ThemeMode } from "../theme";
import type { DataMode, UserProfileResponse, UserSearchItem, WatchlistCapability } from "../types";
import { escapeHtml, safeHttpUrl } from "../utils/sanitize";
import { EChartBox, type RadarChartOption } from "./EChartBox";

interface UserTimelineTabProps {
  mode: DataMode;
  publicMode: boolean;
  watchlistCap?: WatchlistCapability;
  theme: ThemeMode;
  selectedUser: string;
  refreshKey: number;
  onSelectUser: (creator: string, historyMode?: "push" | "replace") => void;
  onNavigateSku: (vendor: string, skuKey?: string) => void;
  onWatchChanged?: () => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

export function UserTimelineTab({
  mode,
  publicMode,
  watchlistCap,
  theme,
  selectedUser,
  refreshKey,
  onSelectUser,
  onNavigateSku,
  onWatchChanged,
  onNotify,
}: UserTimelineTabProps) {
  const effectiveWatchlistCap: WatchlistCapability = watchlistCap ?? {
    readable: true,
    can_create: !publicMode,
    can_import: !publicMode,
    can_delete: !publicMode,
    use_server_storage: !publicMode,
  };
  const useLocalWatchlist = !effectiveWatchlistCap.use_server_storage;
  const [inputVal, setInputVal] = useState(selectedUser);
  const [suggestions, setSuggestions] = useState<UserSearchItem[]>([]);
  const [watchedUsers, setWatchedUsers] = useState<Set<string>>(() => localPrefs.getWatchedUsers());
  const [showDropdown, setShowDropdown] = useState(false);
  const [data, setData] = useState<UserProfileResponse | null>(null);
  const [loading, setLoading] = useState(false);
  const [profileError, setProfileError] = useState<string | null>(null);
  const [watchBusy, setWatchBusy] = useState(false);

  const selectedUserRef = useRef(selectedUser);
  selectedUserRef.current = selectedUser;

  const onSelectUserRef = useRef(onSelectUser);
  onSelectUserRef.current = onSelectUser;

  useEffect(() => {
    setInputVal(selectedUser);
  }, [selectedUser]);

  // 用户名联想搜索：250ms 防抖 + AbortController 取消前序请求
  useEffect(() => {
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      api
        .searchUsers(mode, inputVal, controller.signal)
        .then((res) => {
          setSuggestions(res.items);
          if (!selectedUserRef.current && res.items.length > 0) {
            onSelectUserRef.current(res.items[0].creator, "replace");
          }
        })
        .catch((err) => {
          if (isAbortError(err)) return;
          onNotify(err instanceof Error ? err.message : "搜索用户名失败", true);
        });
    }, 250);

    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [mode, inputVal, refreshKey, onNotify]);

  // 用户画像与时间线加载：接入 AbortController
  useEffect(() => {
    if (!selectedUser) {
      setData(null);
      setProfileError(null);
      setLoading(false);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setProfileError(null);
    api
      .getUserProfile(selectedUser, mode, controller.signal)
      .then((res) => {
        setData(res);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "加载用户档案失败";
        setData(null);
        setProfileError(msg);
        onNotify(msg, true);
      })
      .finally(() => {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      });
    return () => {
      controller.abort();
    };
  }, [selectedUser, mode, refreshKey, onNotify]);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = inputVal.trim();
    if (cleaned) {
      onSelectUser(cleaned, "push");
      setShowDropdown(false);
    }
  };

  const isProfileMatched = Boolean(
    data && selectedUser && data.profile.creator === selectedUser
  );
  const activeData = isProfileMatched ? data : null;

  const isWatched = activeData
    ? useLocalWatchlist
      ? watchedUsers.has(activeData.profile.creator)
      : Boolean(activeData.profile.is_watched)
    : false;
  const canToggleWatch = useLocalWatchlist
    ? true
    : isWatched
      ? effectiveWatchlistCap.can_delete
      : effectiveWatchlistCap.can_create;

  const toggleWatch = async () => {
    if (!activeData || watchBusy || loading) return;
    const creator = activeData.profile.creator;

    if (useLocalWatchlist) {
      try {
        const nextWatched = localPrefs.toggleWatchedUser(creator);
        setWatchedUsers(localPrefs.getWatchedUsers());
        onWatchChanged?.();
        onNotify(nextWatched ? `已关注用户 ${creator}` : `已取消关注用户 ${creator}`);
      } catch (err) {
        onNotify(err instanceof Error ? err.message : "保存用户关注状态失败，请检查浏览器存储权限", true);
      }
      return;
    }

    const nextWatched = !isWatched;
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
        await api.addWatch("user", creator, `特征分 ${activeData.profile.score}`);
      } else {
        await api.removeWatch("user", creator);
      }
      setData((prev) =>
        prev && prev.profile.creator === creator
          ? { ...prev, profile: { ...prev.profile, is_watched: nextWatched } }
          : prev
      );
      onWatchChanged?.();
      onNotify(nextWatched ? `已关注用户 ${creator}` : `已取消关注用户 ${creator}`);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : "更新用户关注状态失败", true);
    } finally {
      setWatchBusy(false);
    }
  };

  const donutOption: RadarChartOption = useMemo(() => {
    const items = activeData?.category_breakdown ?? [];
    const pal = getChartThemePalette(theme);
    return {
      backgroundColor: "transparent",
      tooltip: {
        trigger: "item",
        backgroundColor: pal.tooltipBg,
        borderColor: pal.tooltipBorder,
        textStyle: { color: pal.tooltipText, fontSize: 12 },
        formatter: (params: unknown) => {
          const p = params as { name?: unknown; value?: unknown; percent?: unknown };
          return `${escapeHtml(p.name)}: ${escapeHtml(p.value)} 帖 (${escapeHtml(p.percent)}%)`;
        },
      },
      legend: {
        bottom: 0,
        textStyle: { color: pal.legendText, fontSize: 11 },
      },
      color: [...pal.piePalette],
      series: [
        {
          name: "板块成分",
          type: "pie",
          radius: ["48%", "74%"],
          center: ["50%", "44%"],
          itemStyle: { borderColor: pal.pieBorder, borderWidth: 2 },
          label: { show: false },
          data: items.map((c) => ({ name: c.label, value: c.count })),
        },
      ],
    };
  }, [activeData, theme]);

  // 仅统计本次时间线中的 VPS 买卖帖，发帖偏好不等同于实际成交。
  const activity = useMemo(() => {
    const posts = (activeData?.timeline ?? []).filter(p =>
      p.asset_type === "vps" && (p.direction === "sell" || p.direction === "buy"));
    const top = (field: "vendor" | "sku_label") => {
      const counts = new Map<string, number>();
      for (const item of posts) {
        const label = item[field];
        if (label && label !== "Unknown") counts.set(label, (counts.get(label) ?? 0) + 1);
      }
      return [...counts.entries()].sort((a,b) => b[1] - a[1]).slice(0, 3)
        .map(([name, n]) => name + " × " + n).join("、") || "暂无";
    };
    const dates = posts.map(p => Date.parse(p.pub_date)).filter(Number.isFinite);
    const listings = posts.filter(p=>p.direction==="sell");
    const sells = listings.length;
    const revisions = listings.flatMap(p=>p.quote_history ?? []);
    const revised = listings.filter(p=>p.quote_history?.length).length;
    return { count: posts.length, sells, revised, revisions:revisions.length,
      cuts: revisions.filter(r=>r.after<r.before).length, active:listings.filter(p=>p.open).length, vendors: top("vendor"), plans: top("sku_label"),
      span: dates.length ? Math.floor((Math.max(...dates) - Math.min(...dates)) / 86400000) : null };
  }, [activeData]);
  const profile = activeData?.profile;

  return (
    <div>
      {/* 搜索栏 */}
      <div className="panel" style={{ marginBottom: 16 }}>
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: 12, flexWrap: "wrap" }}>
          <form onSubmit={handleSubmit} className="search-box-wrap">
            <div style={{ position: "relative", flex: 1 }}>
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
                style={{ width: "100%", paddingLeft: 32 }}
                placeholder="输入 NodeSeek 用户名"
                value={inputVal}
                onFocus={() => setShowDropdown(true)}
                onBlur={() => window.setTimeout(() => setShowDropdown(false), 180)}
                onChange={(e) => {
                  setInputVal(e.target.value);
                  setShowDropdown(true);
                }}
              />
              {showDropdown && suggestions.length > 0 && (
                <div className="search-dropdown">
                  {suggestions.slice(0, 10).map((s) => (
                    <button
                      key={s.creator}
                      type="button"
                      onMouseDown={() => {
                        setInputVal(s.creator);
                        onSelectUser(s.creator, "push");
                        setShowDropdown(false);
                      }}
                    >
                      <span>{s.creator}</span>
                      <span className="mono" style={{ color: "var(--text-muted)", fontSize: 12 }}>
                        {s.post_count} 帖
                      </span>
                    </button>
                  ))}
                </div>
              )}
            </div>
            <button type="submit" className="btn btn-primary">
              查询档案
            </button>
          </form>

          {suggestions.length > 0 && (
            <div className="tag-row">
              <span style={{ fontSize: 12, color: "var(--text-muted)" }}>快捷切换：</span>
              {suggestions.slice(0, 5).map((s) => (
                <button
                  key={s.creator}
                  className={`pill-btn ${selectedUser === s.creator ? "active" : ""}`}
                  onClick={() => onSelectUser(s.creator, "push")}
                >
                  {s.creator}
                </button>
              ))}
            </div>
          )}
        </div>
      </div>

      {loading ? (
        <LoadingRows label="正在加载交易记录" />
      ) : profileError ? (
        <div className="panel empty-state">加载用户档案失败：{profileError}</div>
      ) : !activeData || !profile ? (
        <div className="panel"><EmptyState>输入用户名，查看交易记录与报价变化。</EmptyState></div>
      ) : (
        <>
          {/* 双栏用户画像 + 板块成分环形图 */}
          <div className="profile-grid">
            <div className="panel">
              <div className="panel-header">
                <div className="panel-title">
                  <User size={16} color="var(--accent-cyan)" />
                  {profile.creator}
                  <span className={`badge badge-${profile.risk_level}`}>{RISK_LABEL[profile.risk_level]}</span>
                </div>
                <button
                  className="btn btn-sm"
                  onClick={() => void toggleWatch()}
                  disabled={watchBusy || loading || !isProfileMatched || !canToggleWatch}
                  title={
                    !canToggleWatch
                      ? isWatched
                        ? "暂时无法取消关注"
                        : "暂时无法添加关注"
                      : undefined
                  }
                >
                  <Star
                    size={13}
                    fill={isWatched ? "var(--accent-amber)" : "none"}
                    color={isWatched ? "var(--accent-amber)" : "currentColor"}
                  />
                  {isWatched ? "已关注" : "关注用户"}
                </button>
              </div>

              <div className="score-hero">
                <div className={`score-circle ${profile.risk_level}`}>
                  <div className="score-num mono">{profile.score}</div>
                  <div style={{ fontSize: 10, opacity: 0.8 }}>特征分</div>
                </div>
                <div>
                  <div className="tag-row" style={{ marginBottom: 8 }}>
                    {profile.tags.map((tag) => (
                      <span key={tag} className={`badge ${getTraderTagBadgeClass(tag)}`}>
                        {tag}
                      </span>
                    ))}
                  </div>
                  <div className="mono" style={{ fontSize: 12, color: "var(--text-secondary)" }}>
                    全站发帖 {profile.total_posts} · VPS 交易 {profile.vps_trade_posts} ({Math.round(profile.trade_ratio * 100)}%) ·
                    近 30 天收 {profile.recent_30d_buys} / 出 {profile.recent_30d_sells}
                  </div>
                </div>
              </div>

              {/* 按每项满分分别展示得分，避免把分数当成概率 */}
              <div className="breakdown-list">
                {[
                  { label: "同款低买高卖", val: profile.breakdown.flip_score, max: 40 },
                  { label: "交易帖占比", val: profile.breakdown.ratio_score, max: 20 },
                  { label: "近 30 天出货频次", val: profile.breakdown.freq_score, max: 20 },
                  { label: "同款溢价偏离", val: profile.breakdown.premium_score, max: 20 },
                ].map((dim) => (
                  <div key={dim.label}>
                    <div className="breakdown-item-head">
                      <span>{dim.label}</span>
                      <span className="mono">
                        {dim.val} / {dim.max}
                      </span>
                    </div>
                    <div className="progress-track">
                      <div
                        className="progress-fill"
                        style={{ width: `${Math.min(100, (dim.val / dim.max) * 100)}%` }}
                      />
                    </div>
                  </div>
                ))}
              </div>
            </div>

            {activity.count > 0 && <section className="panel user-activity">
              <div className="panel-title">卖家交易画像</div>
              <p>时间线内 {activity.count} 条 VPS 买卖帖</p>
              <div className="progress-track"><div className="progress-fill"
                style={{width: activity.sells / activity.count * 100 + "%"}} /></div>
              <div className="quote-head">
                <span>挂单 {activity.sells} · {Math.round(activity.sells / activity.count * 100)}%</span>
                <span>求购 {activity.count - activity.sells}</span>
              </div>
              <div className="quote-grid">
                <span>仍在售<b>{activity.active} 帖</b></span>
                <span>有改价记录<b>{activity.revised} 帖</b></span>
                <span>降价 / 改价<b>{activity.cuts} / {activity.revisions} 次</b></span>
              </div>
              <p>改价占挂单 {activity.sells ? Math.round(activity.revised/activity.sells*100) : 0}% · 仅统计采集后观察到的变化</p>
              <p>常见商家　{activity.vendors}</p>
              <p>常见机型　{activity.plans}</p>
              {activity.span != null && <p>首末发帖间隔　{activity.span ? activity.span + " 天" : "不足一天"}</p>}
            </section>}
            <div className="panel">
              <div className="panel-title" style={{ marginBottom: 8 }}>
                发帖分布
              </div>
              <div style={{ fontSize: 12, color: "var(--text-muted)", marginBottom: 6 }}>
                展示该账号在交易区与技术/测评/日常板块的活跃分布
              </div>
              {activeData.category_breakdown.length === 0 ? (
                <EmptyState>暂无发帖成分数据</EmptyState>
              ) : (
                <EChartBox option={donutOption} height={240} />
              )}
            </div>
          </div>

          {/* 同机低收高出记录卡片 */}
          <div className="panel" style={{ marginBottom: 16 }}>
            <div className="panel-header">
              <div className="panel-title">
                <Repeat size={16} color="var(--accent-rose)" />
                同款低买高卖记录
                <span className="badge badge-high mono">{activeData.flip_pairs.length} 组</span>
              </div>
              {profile.est_profit_cny > 0 && (
                <span className="mono" style={{ fontSize: 13, color: "var(--status-danger-text)", fontWeight: 700 }}>
                  累计估算净价差：{formatCny(profile.est_profit_cny, true)}
                </span>
              )}
            </div>

            {activeData.flip_pairs.length === 0 ? (
              <EmptyState>近 30 天暂无同款低买高卖记录。</EmptyState>
            ) : (
              <div className="flip-grid">
                {activeData.flip_pairs.map((fp) => {
                  const safeBuyHref = safeHttpUrl(fp.buy_link);
                  const safeSellHref = safeHttpUrl(fp.sell_link);
                  return (
                    <div key={fp.id} className="flip-card">
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: 8 }}>
                        <button
                          className="link-btn"
                          onClick={() => onNavigateSku("ALL", fp.sku_key)}
                        >
                          {fp.sku_label}
                        </button>
                        <span className="badge badge-high mono">
                          {fp.hold_days} 天 · 估算差价 {formatCny(fp.profit_cny, true)}
                        </span>
                      </div>

                      <div className="flip-legs">
                        <div>
                          <span className="badge badge-buy" style={{ marginRight: 6 }}>
                            求购{fp.buy_premium_cny != null ? "溢价" : "总价"} {formatCny(fp.buy_premium_cny ?? fp.buy_price_cny, fp.buy_premium_cny !== null)}
                          </span>
                          <span className="mono" style={{ color: "var(--text-muted)", marginRight: 6 }}>
                            {formatShortDate(fp.buy_date)}
                          </span>
                          {safeBuyHref ? (
                            <a href={safeBuyHref} target="_blank" rel="noreferrer noopener">
                              {fp.buy_title} <ExternalLink size={11} />
                            </a>
                          ) : (
                            <span>{fp.buy_title}</span>
                          )}
                        </div>
                        <div style={{ color: "var(--text-muted)", paddingLeft: 10 }}>
                          <ArrowRight size={12} style={{ verticalAlign: "middle" }} /> 加价挂出
                        </div>
                        <div>
                          <span className="badge badge-sell" style={{ marginRight: 6 }}>
                            挂单{fp.sell_premium_cny != null ? "溢价" : "总价"} {formatCny(fp.sell_premium_cny ?? fp.sell_price_cny, fp.sell_premium_cny !== null)}
                          </span>
                          <span className="mono" style={{ color: "var(--text-muted)", marginRight: 6 }}>
                            {formatShortDate(fp.sell_date)}
                          </span>
                          {safeSellHref ? (
                            <a href={safeSellHref} target="_blank" rel="noreferrer noopener">
                              {fp.sell_title} <ExternalLink size={11} />
                            </a>
                          ) : (
                            <span>{fp.sell_title}</span>
                          )}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* 完整发帖时间轴 */}
          <div className="panel">
            <div className="panel-header">
              <div className="panel-title">
                完整发帖时间轴
                <span className="badge badge-neutral mono">{activeData.timeline.length} 帖</span>
              </div>
            </div>

            {activeData.timeline.length === 0 ? (
              <EmptyState>暂无该用户的帖子记录</EmptyState>
            ) : (
              <div className="timeline-list">
                {activeData.timeline.map((item) => {
                  const safeItemHref = safeHttpUrl(item.link);
                  return (
                    <div key={item.post_id} className={`timeline-node ${item.direction || ""}`}>
                      <div className="tag-row" style={{ marginBottom: 6 }}>
                        <span className="mono" style={{ fontSize: 11, color: "var(--text-muted)" }}>
                          {formatDateTime(item.pub_date)}
                        </span>
                        <span className="badge badge-neutral">{item.category_label}</span>
                        {item.asset_type === "vps" && item.direction && (
                          <span
                            className={`badge ${
                              item.direction === "sell"
                                ? "badge-sell"
                                : item.direction === "buy"
                                  ? "badge-buy"
                                  : "badge-neutral"
                            }`}
                          >
                            {item.direction === "sell" ? "挂单" : item.direction === "buy" ? "求购" : "交易"}
                          </span>
                        )}
                        {item.trade_status === "closed" && (
                          <span className="badge badge-closed">
                            {item.direction === "buy" ? "已收" : item.direction === "sell" ? "已出" : "已完结"}
                          </span>
                        )}
                        {item.sku_label && item.sku_key && item.sku_key !== "unknown" && item.sku_key !== "non_vps" && (
                          <button
                            className="badge badge-info"
                            style={{ cursor: "pointer" }}
                            onClick={() => onNavigateSku(item.vendor || "ALL", item.sku_key || undefined)}
                          >
                            {item.sku_label}
                          </button>
                        )}
                        {item.net_premium_cny !== null && (
                          <span className="badge badge-neutral mono">
                            {priceModeLabel(item.price_mode)} · 净溢价 {formatCny(item.net_premium_cny, true)}
                          </span>
                        )}
                        {!!item.quote_history?.length && <span className="badge badge-info">改价 {item.quote_history.length} 次</span>}
                        {item.is_demo && <span className="badge badge-neutral">演示</span>}
                      </div>
                      <div>
                        {safeItemHref ? (
                          <a
                            href={safeItemHref}
                            target="_blank"
                            rel="noreferrer noopener"
                            style={{ color: "var(--text-primary)", fontWeight: 500 }}
                          >
                            {item.title} <ExternalLink size={12} style={{ verticalAlign: "middle", opacity: 0.7 }} />
                          </a>
                        ) : (
                          <span style={{ color: "var(--text-primary)", fontWeight: 500 }}>{item.title}</span>
                        )}
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}
