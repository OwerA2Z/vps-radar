import React, { useEffect, useState } from "react";
import {
  ChevronDown,
  ChevronUp,
  Newspaper,
  Sparkles,
  TrendingDown,
  TrendingUp,
} from "lucide-react";
import { api, formatDateTime, isAbortError } from "../api";
import type { DataMode, DigestPeriodType, MarketDigestItem } from "../types";

interface MarketDigestCardProps {
  mode: DataMode;
  refreshTick: number;
  onSelectSku?: (skuKey: string) => void;
  onSelectUser?: (creator: string) => void;
}

/** 将单行内 **加粗** 片段安全拆分为 React 节点（严禁 dangerouslySetInnerHTML）。 */
function renderInlineBold(text: string): React.ReactNode {
  const parts = text.split(/(\*\*[^*]+\*\*)/g);
  return parts.map((part, idx) => {
    if (part.startsWith("**") && part.endsWith("**") && part.length > 4) {
      return <strong key={idx}>{part.slice(2, -2)}</strong>;
    }
    return <React.Fragment key={idx}>{part}</React.Fragment>;
  });
}

function SafeMarkdownBlocks({ content }: { content: string }) {
  const lines = content.split(/\r?\n/);
  const blocks: React.ReactNode[] = [];
  let listItems: string[] = [];

  const flushList = (keyPrefix: string) => {
    if (listItems.length === 0) return;
    blocks.push(
      <ul key={keyPrefix} className="digest-md-list">
        {listItems.map((item, idx) => (
          <li key={idx}>{renderInlineBold(item)}</li>
        ))}
      </ul>
    );
    listItems = [];
  };

  lines.forEach((rawLine, idx) => {
    const line = rawLine.trim();
    if (!line) {
      flushList(`ul-${idx}`);
      return;
    }
    if (line.startsWith("### ")) {
      flushList(`ul-${idx}`);
      blocks.push(
        <h5 key={`h5-${idx}`} className="digest-md-h4">
          {renderInlineBold(line.slice(4))}
        </h5>
      );
      return;
    }
    if (line.startsWith("## ") || line.startsWith("# ")) {
      flushList(`ul-${idx}`);
      const stripped = line.replace(/^#{1,3}\s+/, "");
      blocks.push(
        <h4 key={`h4-${idx}`} className="digest-md-h3">
          {renderInlineBold(stripped)}
        </h4>
      );
      return;
    }
    if (/^(?:[-*•]|\d+\.)\s+/.test(line)) {
      listItems.push(line.replace(/^(?:[-*•]|\d+\.)\s+/, ""));
      return;
    }
    flushList(`ul-${idx}`);
    blocks.push(
      <p key={`p-${idx}`} className="digest-md-p">
        {renderInlineBold(line)}
      </p>
    );
  });

  flushList("ul-end");
  return <div className="digest-md-body">{blocks}</div>;
}

export const MarketDigestCard: React.FC<MarketDigestCardProps> = ({
  mode,
  refreshTick,
  onSelectSku,
  onSelectUser,
}) => {
  const [period, setPeriod] = useState<DigestPeriodType>("daily");
  const [items, setItems] = useState<MarketDigestItem[]>([]);
  const [selectedId, setSelectedId] = useState<number | null>(null);
  const [expanded, setExpanded] = useState(false);
  const [loading, setLoading] = useState(false);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setErrorMsg(null);
    api
      .getDigests(period, mode, 10, controller.signal)
      .then((res) => {
        const list = res.items || [];
        setItems(list);
        setSelectedId((prev) =>
          prev !== null && list.some((it) => it.id === prev) ? prev : (list[0]?.id ?? null)
        );
      })
      .catch((err) => {
        if (isAbortError(err)) return;
        setItems([]);
        setSelectedId(null);
        setErrorMsg(err instanceof Error ? err.message : "加载行情简报失败");
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [period, mode, refreshTick]);

  const current = items.find((it) => it.id === selectedId) || items[0] || null;
  const vol = current?.stats?.volume;
  const risers = current?.stats?.price_movers?.risers || [];
  const fallers = current?.stats?.price_movers?.fallers || [];
  const topFlips = current?.stats?.top_flips || [];

  return (
    <section className="panel digest-card">
      <div className="panel-header">
        <div className="panel-title">
          <Newspaper size={16} color="var(--accent-cyan)" />
          行情简报（日报 / 周报）
          {current && (
            <span className={`badge ${current.source === "llm" ? "badge-info" : "badge-neutral"}`}>
              {current.source === "llm" ? (
                <>
                  <Sparkles size={11} />
                  AI 润色{current.ai_model ? ` · ${current.ai_model}` : ""}
                </>
              ) : (
                "规则统计"
              )}
            </span>
          )}
        </div>

        <div className="filters-row">
          <div className="segmented" role="tablist" aria-label="简报周期切换">
            <button
              className={period === "daily" ? "active" : ""}
              onClick={() => setPeriod("daily")}
            >
              日报 (24h)
            </button>
            <button
              className={period === "weekly" ? "active" : ""}
              onClick={() => setPeriod("weekly")}
            >
              周报 (7D)
            </button>
          </div>

          {items.length > 1 && (
            <select
              className="select"
              value={current?.id ?? ""}
              onChange={(e) => setSelectedId(Number(e.target.value))}
              aria-label="选择历史简报期次"
            >
              {items.map((it) => (
                <option key={it.id} value={it.id}>
                  {it.stats?.period_label || it.digest_key}
                </option>
              ))}
            </select>
          )}

          {current && (
            <button className="btn btn-sm" onClick={() => setExpanded((v) => !v)}>
              {expanded ? (
                <>
                  <ChevronUp size={13} />
                  收起全文
                </>
              ) : (
                <>
                  <ChevronDown size={13} />
                  展开全文
                </>
              )}
            </button>
          )}
        </div>
      </div>

      {loading ? (
        <div className="empty-box" style={{ padding: "18px 12px" }}>
          正在加载行情简报...
        </div>
      ) : errorMsg ? (
        <div className="empty-box" style={{ padding: "18px 12px" }}>
          {errorMsg}
        </div>
      ) : !current ? (
        <div className="empty-box" style={{ padding: "18px 12px" }}>
          暂无已生成的{period === "daily" ? "行情日报" : "行情周报"}。管理员可在「管理后台 → 常规设置」中一键生成或开启定时生成。
        </div>
      ) : (
        <div className="digest-card-content">
          <div className="digest-headline-row">
            <div className="digest-headline-title">{current.title}</div>
            <div className="digest-headline-meta mono">
              生成于 {formatDateTime(current.created_at)}
              {current.pushed_at ? ` · 已推送 ${formatDateTime(current.pushed_at)}` : ""}
            </div>
          </div>

          {vol && (
            <div className="digest-kpi-strip">
              <span className="digest-kpi-chip mono">
                交易 <strong>{vol.total_trades}</strong>（Ask {vol.ask_count} / Bid {vol.bid_count}）
              </span>
              <span className="digest-kpi-chip mono">
                已完结 <strong>{vol.closed_count}</strong>
              </span>
              <span className="digest-kpi-chip mono">
                活跃商家 <strong>{vol.active_vendors}</strong>
              </span>
              <span className="digest-kpi-chip mono">
                新增预警 <strong>{vol.new_alerts}</strong>
              </span>
              <span className="digest-kpi-chip mono">
                新闭环 <strong>{vol.new_flips}</strong>
              </span>
            </div>
          )}

          {(risers.length > 0 || fallers.length > 0 || topFlips.length > 0) && (
            <div className="digest-highlights-row">
              {risers.slice(0, 2).map((r) => (
                <button
                  key={`up-${r.sku_key}`}
                  type="button"
                  className="digest-mover-pill up mono"
                  onClick={() => onSelectSku?.(r.sku_key)}
                >
                  <TrendingUp size={12} />
                  {r.sku_label} +¥{r.delta_cny}
                </button>
              ))}
              {fallers.slice(0, 2).map((f) => (
                <button
                  key={`dn-${f.sku_key}`}
                  type="button"
                  className="digest-mover-pill down mono"
                  onClick={() => onSelectSku?.(f.sku_key)}
                >
                  <TrendingDown size={12} />
                  {f.sku_label} -¥{Math.abs(f.delta_cny)}
                </button>
              ))}
              {topFlips.slice(0, 1).map((fp, idx) => (
                <button
                  key={`fp-${fp.creator}-${idx}`}
                  type="button"
                  className="digest-mover-pill flip mono"
                  onClick={() => onSelectUser?.(fp.creator)}
                >
                  倒手 {fp.creator} · {fp.sku_label} +¥{fp.profit_cny}
                </button>
              ))}
            </div>
          )}

          {expanded ? (
            <SafeMarkdownBlocks content={current.summary_md} />
          ) : (
            <div className="digest-preview-box">
              <SafeMarkdownBlocks
                content={current.summary_md.split(/\r?\n/).slice(0, 6).join("\n")}
              />
            </div>
          )}
        </div>
      )}
    </section>
  );
};
