import { useEffect, useMemo, useRef, useState } from "react";
import { ExternalLink, Star, TrendingUp } from "lucide-react";
import { api, formatCny, formatShortDate, isAbortError, priceModeLabel } from "../api";
import { localPrefs } from "../storage";
import type { DataMode, PriceMetric, SkuSummary, SkuTrendResponse, VendorMeta } from "../types";
import { escapeHtml, safeHttpUrl } from "../utils/sanitize";
import { EChartBox, type RadarChartOption } from "./EChartBox";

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

interface TrendTabProps {
  mode: DataMode;
  publicMode: boolean;
  initialVendor: string;
  initialSkuKey: string | null;
  refreshKey: number;
  onRouteChange?: (
    next: { vendor: string; sku: string | null },
    historyMode?: "push" | "replace"
  ) => void;
  onNavigateUser: (creator: string) => void;
  onNotify: (msg: string, isError?: boolean) => void;
}

export function TrendTab({
  mode,
  publicMode,
  initialVendor,
  initialSkuKey,
  refreshKey,
  onRouteChange,
  onNavigateUser,
  onNotify,
}: TrendTabProps) {
  const [vendors, setVendors] = useState<VendorMeta[]>([]);
  const [selectedVendor, setSelectedVendor] = useState<string>(initialVendor || "ALL");
  const [skus, setSkus] = useState<SkuSummary[]>([]);
  const [skusLoadedKey, setSkusLoadedKey] = useState<string | null>(null);
  const [loadingSkus, setLoadingSkus] = useState(false);
  const [skusError, setSkusError] = useState<string | null>(null);
  const [watchedSkus, setWatchedSkus] = useState<Set<string>>(() => localPrefs.getWatchedSkus());
  const [selectedSku, setSelectedSku] = useState<string | null>(initialSkuKey);
  const [metric, setMetric] = useState<PriceMetric>("net_premium");
  const [trend, setTrend] = useState<SkuTrendResponse | null>(null);
  const [loadingTrend, setLoadingTrend] = useState(false);
  const [trendError, setTrendError] = useState<string | null>(null);
  const [watchBusy, setWatchBusy] = useState(false);

  const currentListKey = `${mode}|${selectedVendor}`;
  const isSkuListReady = !loadingSkus && skusLoadedKey === currentListKey;

  const selectedVendorRef = useRef<string>(selectedVendor);
  selectedVendorRef.current = selectedVendor;

  const selectedSkuRef = useRef<string | null>(selectedSku);
  selectedSkuRef.current = selectedSku;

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

  // 外部路由变更（如导航直达或浏览器前进/后退）原子同步 vendor 与 sku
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
  }, [initialVendor, initialSkuKey]);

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
  }, [mode, selectedVendor, refreshKey, onNotify]);

  useEffect(() => {
    if (!selectedSku) {
      setTrend(null);
      setTrendError(null);
      setLoadingTrend(false);
      return;
    }
    const controller = new AbortController();
    setLoadingTrend(true);
    setTrendError(null);
    api
      .getSkuTrend(selectedSku, mode, metric, controller.signal)
      .then((res) => {
        setTrend(res);
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        const msg = err instanceof Error ? err.message : "加载机型价格趋势失败";
        setTrend(null);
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
  }, [selectedSku, mode, metric, refreshKey, onNotify]);

  const isTrendMatched = Boolean(trend && selectedSku && trend.sku.sku_key === selectedSku);
  const activeTrend = isTrendMatched ? trend : null;

  const isCurrentWatched = activeTrend
    ? publicMode
      ? watchedSkus.has(activeTrend.sku.sku_key)
      : Boolean(activeTrend.sku.is_watched)
    : false;

  const toggleWatchSku = async () => {
    if (!activeTrend || watchBusy || loadingTrend) return;
    const skuKey = activeTrend.sku.sku_key;
    const skuLabel = activeTrend.sku.sku_label;

    if (publicMode) {
      const nextWatched = localPrefs.toggleWatchedSku(skuKey);
      setWatchedSkus(localPrefs.getWatchedSkus());
      onNotify(nextWatched ? `已关注 ${skuLabel}` : `已取消关注 ${skuLabel}`);
      return;
    }

    const nextWatched = !isCurrentWatched;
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
    onRouteChange?.({ vendor: vendorName, sku: null }, "push");
  };

  const handleSelectSku = (skuKey: string) => {
    // 仅允许操作与当前商家/模式一致的已就绪列表，杜绝写入混合路由
    if (!isSkuListReady) return;
    setSelectedSku(skuKey);
    selectedSkuRef.current = skuKey;
    onRouteChange?.({ vendor: selectedVendor, sku: skuKey }, "push");
  };

  const chartOption: RadarChartOption = useMemo(() => {
    if (!activeTrend) return {};
    const metricLabel = metric === "net_premium" ? "净溢价 (¥)" : "一口总价 (¥)";
    const formatAxisDate = createAxisDateFormatter(activeTrend.timezone);

    return {
      backgroundColor: "transparent",
      tooltip: {
        trigger: "item",
        backgroundColor: "#111824",
        borderColor: "#2e435f",
        textStyle: { color: "#e6eef8", fontSize: 12 },
        formatter: (params: unknown) => {
          const p = params as {
            seriesName: string;
            seriesType: string;
            data: {
              value: [string | number, number];
              raw?: {
                title: string;
                creator: string;
                price_mode: string;
                expire_date: string | null;
                net_premium_cny: number | null;
                ask_price_cny: number | null;
                transfer_type: string;
              };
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
              `日中位数：<b style="color:#38bdf8">¥${escapeHtml(v)}</b>（${escapeHtml(p.data.count ?? 0)} 条）`,
            ].join("");
          }
          const raw = p.data.raw;
          if (!raw) return "";
          const transferSuffix = raw.transfer_type ? ` · ${escapeHtml(raw.transfer_type)}` : "";
          return [
            `<div style="font-weight:600;max-width:300px;white-space:normal;margin-bottom:6px">${escapeHtml(raw.title)}</div>`,
            `方向：<b>${escapeHtml(p.seriesName)}</b><br/>`,
            `作者：<span style="color:#38bdf8">${escapeHtml(raw.creator)}</span><br/>`,
            `口径：${escapeHtml(priceModeLabel(raw.price_mode))}<br/>`,
            `净溢价：<b>${escapeHtml(formatCny(raw.net_premium_cny, true))}</b> · 一口价：${escapeHtml(formatCny(raw.ask_price_cny))}<br/>`,
            `到期日：${escapeHtml(raw.expire_date || "未注明")}${transferSuffix}`,
          ].join("");
        },
      },
      legend: {
        top: 0,
        textStyle: { color: "#93a6be", fontSize: 12 },
      },
      grid: { left: 56, right: 24, top: 42, bottom: 38 },
      xAxis: {
        type: "time",
        axisLine: { lineStyle: { color: "#26364d" } },
        axisLabel: {
          color: "#93a6be",
          fontSize: 11,
          formatter: (val: number) => formatAxisDate(val),
        },
        splitLine: { show: false },
      },
      yAxis: {
        type: "value",
        name: metricLabel,
        nameTextStyle: { color: "#93a6be", fontSize: 11 },
        axisLabel: { color: "#93a6be", fontSize: 11, formatter: "¥{value}" },
        splitLine: { lineStyle: { color: "#1a2536", type: "dashed" } },
      },
      series: [
        {
          name: "Ask 挂单散点",
          type: "scatter",
          symbolSize: 10,
          itemStyle: { color: "rgba(239, 68, 68, 0.85)", borderColor: "#fecaca", borderWidth: 1 },
          data: activeTrend.ask_points
            .map((pt) => ({
              value: [parseIsoToMs(pt.timestamp), pt.value] as [number, number],
              raw: pt,
            }))
            .filter((item) => Number.isFinite(item.value[0])),
        },
        {
          name: "Bid 求购散点",
          type: "scatter",
          symbol: "diamond",
          symbolSize: 10,
          itemStyle: { color: "rgba(16, 185, 129, 0.9)", borderColor: "#a7f3d0", borderWidth: 1 },
          data: activeTrend.bid_points
            .map((pt) => ({
              value: [parseIsoToMs(pt.timestamp), pt.value] as [number, number],
              raw: pt,
            }))
            .filter((item) => Number.isFinite(item.value[0])),
        },
        {
          name: "Ask 日中位数",
          type: "line",
          smooth: 0.25,
          symbol: "circle",
          symbolSize: 6,
          lineStyle: { color: "#f87171", width: 2.2 },
          itemStyle: { color: "#f87171" },
          data: activeTrend.ask_daily_median
            .map((d) => ({
              value: [parseIsoToMs(d.midday_iso || `${d.date}T12:00:00+08:00`), d.median] as [number, number],
              dateLabel: d.date,
              count: d.count,
            }))
            .filter((item) => Number.isFinite(item.value[0])),
        },
        {
          name: "Bid 日中位数",
          type: "line",
          smooth: 0.25,
          symbol: "diamond",
          symbolSize: 6,
          lineStyle: { color: "#34d399", width: 2.2, type: "dashed" },
          itemStyle: { color: "#34d399" },
          data: activeTrend.bid_daily_median
            .map((d) => ({
              value: [parseIsoToMs(d.midday_iso || `${d.date}T12:00:00+08:00`), d.median] as [number, number],
              dateLabel: d.date,
              count: d.count,
            }))
            .filter((item) => Number.isFinite(item.value[0])),
        },
      ],
    };
  }, [activeTrend, metric]);

  const primaryVendors = vendors.filter((v) => v.priority === 1);
  const otherVendors = vendors.filter((v) => v.priority !== 1);

  return (
    <div className="trend-layout">
      {/* 左侧商家与 SKU 选择器 */}
      <div className="panel">
        <div className="panel-title" style={{ marginBottom: 10 }}>
          <TrendingUp size={15} color="#38bdf8" />
          商家与机型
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

        {!isSkuListReady ? (
          <div className="empty-state">
            {skusError ? `机型列表加载失败：${skusError}` : "正在加载机型列表..."}
          </div>
        ) : skus.length === 0 ? (
          <div className="empty-state">该筛选下暂无已解析 SKU 行情</div>
        ) : (
          <div className="sku-list">
            {skus.map((sku) => (
              <button
                key={sku.sku_key}
                className={`sku-item ${selectedSku === sku.sku_key ? "active" : ""}`}
                onClick={() => handleSelectSku(sku.sku_key)}
                disabled={!isSkuListReady}
              >
                <div className="sku-item-top">
                  <span>{sku.sku_label}</span>
                  <span className="mono" style={{ color: "#38bdf8", fontSize: 12 }}>
                    {formatCny(sku.median_ask_premium_cny, true)}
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
            ))}
          </div>
        )}
      </div>

      {/* 右侧趋势图 + 原始交易表 */}
      <div style={{ display: "flex", flexDirection: "column", gap: 16 }}>
        <div className="panel">
          <div className="panel-header">
            <div>
              <div className="panel-title">
                {activeTrend?.sku.sku_label ||
                  (loadingTrend ? "正在加载机型行情..." : "请选择左侧 VPS 机型")}
                {activeTrend?.sku.region && (
                  <span className="badge badge-neutral">{activeTrend.sku.region}</span>
                )}
              </div>
              <div style={{ fontSize: 12, color: "var(--text-muted)", marginTop: 2 }}>
                红色为卖家挂单 Ask，绿色为买家求购 Bid，折线为按日聚合中位数
              </div>
            </div>

            <div className="filter-row">
              <div className="segmented">
                <button
                  className={metric === "net_premium" ? "active" : ""}
                  onClick={() => setMetric("net_premium")}
                >
                  净溢价口径
                </button>
                <button
                  className={metric === "ask_price" ? "active" : ""}
                  onClick={() => setMetric("ask_price")}
                >
                  一口总价口径
                </button>
              </div>
              {activeTrend && (
                <button
                  className="btn btn-sm"
                  onClick={() => void toggleWatchSku()}
                  disabled={watchBusy || loadingTrend || !isTrendMatched}
                >
                  <Star
                    size={13}
                    fill={isCurrentWatched ? "#f59e0b" : "none"}
                    color={isCurrentWatched ? "#f59e0b" : "currentColor"}
                  />
                  {isCurrentWatched ? "已关注机型" : "关注机型"}
                </button>
              )}
            </div>
          </div>

          {activeTrend && (
            <div className="stat-strip">
              <div className="stat-mini">
                <div className="stat-mini-label">Ask 挂单中位数</div>
                <div className="stat-mini-value mono" style={{ color: "#fda4af" }}>
                  {formatCny(activeTrend.sku.ask_median, metric === "net_premium")}
                </div>
              </div>
              <div className="stat-mini">
                <div className="stat-mini-label">Bid 求购中位数</div>
                <div className="stat-mini-value mono" style={{ color: "#6ee7b7" }}>
                  {formatCny(activeTrend.sku.bid_median, metric === "net_premium")}
                </div>
              </div>
              <div className="stat-mini">
                <div className="stat-mini-label">最新 Ask 挂单</div>
                <div className="stat-mini-value mono">
                  {formatCny(activeTrend.sku.latest_ask, metric === "net_premium")}
                </div>
              </div>
              <div className="stat-mini">
                <div className="stat-mini-label">区间中位变化</div>
                <div
                  className="stat-mini-value mono"
                  style={{
                    color:
                      (activeTrend.sku.delta_cny ?? 0) > 0
                        ? "#f87171"
                        : (activeTrend.sku.delta_cny ?? 0) < 0
                        ? "#34d399"
                        : undefined,
                  }}
                >
                  {formatCny(activeTrend.sku.delta_cny, true)}
                </div>
              </div>
            </div>
          )}

          {loadingTrend ? (
            <div className="empty-state">加载行情趋势中...</div>
          ) : trendError ? (
            <div className="empty-state">行情趋势加载失败：{trendError}</div>
          ) : !activeTrend ||
            (activeTrend.ask_points.length === 0 && activeTrend.bid_points.length === 0) ? (
            <div className="empty-state">
              当前口径下暂无可绘制价格样本（部分帖子可能未标明总价或溢价，可切换口径查看）。
            </div>
          ) : (
            <EChartBox option={chartOption} height={340} />
          )}
        </div>

        {/* 原始交易记录表 */}
        <div className="panel">
          <div className="panel-header">
            <div className="panel-title">
              原始交易记录
              <span className="badge badge-neutral mono">{activeTrend?.records.length ?? 0} 条</span>
            </div>
          </div>

          {loadingTrend ? (
            <div className="empty-state">加载原始交易记录中...</div>
          ) : !activeTrend || activeTrend.records.length === 0 ? (
            <div className="empty-state">暂无记录</div>
          ) : (
            <div className="table-wrap">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>时间</th>
                    <th>方向</th>
                    <th>标题</th>
                    <th>作者</th>
                    <th>价格模式</th>
                    <th>净溢价</th>
                    <th>一口总价</th>
                    <th>到期日 / 交割</th>
                  </tr>
                </thead>
                <tbody>
                  {activeTrend.records.map((rec) => {
                    const safeHref = safeHttpUrl(rec.link);
                    return (
                      <tr key={rec.post_id}>
                        <td className="mono" style={{ whiteSpace: "nowrap", fontSize: 12 }}>
                          {formatShortDate(rec.pub_date)}
                        </td>
                        <td>
                          <span className={`badge ${rec.direction === "sell" ? "badge-sell" : "badge-buy"}`}>
                            {rec.direction === "sell" ? "出 Ask" : rec.direction === "buy" ? "收 Bid" : "未知"}
                          </span>
                        </td>
                        <td style={{ maxWidth: 320 }}>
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
                        </td>
                        <td>
                          <button className="link-btn" onClick={() => onNavigateUser(rec.creator)}>
                            {rec.creator}
                          </button>
                        </td>
                        <td>
                          <span className="badge badge-neutral">{priceModeLabel(rec.price_mode)}</span>
                        </td>
                        <td className="mono" style={{ fontWeight: 600, color: "#38bdf8" }}>
                          {formatCny(rec.net_premium_cny, true)}
                        </td>
                        <td className="mono">{formatCny(rec.ask_price_cny)}</td>
                        <td style={{ fontSize: 12, color: "var(--text-secondary)", whiteSpace: "nowrap" }}>
                          {rec.expire_date || "—"} {rec.transfer_type ? `· ${rec.transfer_type}` : ""}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
