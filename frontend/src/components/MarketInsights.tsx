import { safeHttpUrl } from "../utils/sanitize";
import { useState } from "react";
import { ArrowUpRight, BarChart3 } from "lucide-react";
import { formatCny, formatShortDate } from "../api";
import type { MarketPulse } from "../types";

const views = {
  hot: { title: "热门机型", hint: "近 7 天 · 按交易帖数排名", empty: "近 7 天暂无已识别机型的交易帖" },
  movers: { title: "溢价涨跌", hint: "近 7 天 · 首末报价日挂单净溢价中位数之差", empty: "暂无跨日溢价变化" },
  bargains: { title: "低价挂单", hint: "近 7 天 · 低于同款基准的在售挂单净溢价", empty: "近 7 天暂无符合条件的在售挂单" },
};

export function MarketInsights({ pulse, onSelect }: {
  pulse: MarketPulse;
  onSelect: (vendor: string, sku: string) => void;
}) {
  const [view, setView] = useState<keyof typeof views>("hot");
  const total = pulse.days.reduce((sum, day) => sum + day.count, 0);
  const peak = Math.max(1, ...pulse.days.map(day => day.count));
  const today = pulse.days[pulse.days.length - 1];
  const entries = pulse[view];
  // 没有交易帖时留一个明确提示，不展示两块空图表。
  if (!total) return <p className="pulse-empty">近 7 天暂无交易帖</p>;

  return (
    <section className="pulse" aria-label="近七天行情">
      <div className="panel pulse-volume">
        <div className="pulse-head">
          <h2 className="panel-title"><BarChart3 size={17} /> 交易热度</h2>
          <span>近 7 天共 {total} 帖</span>
        </div>
        <div className="pulse-today">今日新增 <strong>{today.count}</strong> 帖</div>
        <div className="pulse-bars">
          {pulse.days.map(day => (
            <div key={day.date} title={day.date}>
              <b>{day.count}</b>
              <i style={{ height: day.count / peak * 78 }} />
              <span>{day === today ? "今天" : day.date.slice(5)}</span>
            </div>
          ))}
        </div>
      </div>
      <div className="panel pulse-ranking">
        <div className="segmented" role="group" aria-label="行情排行">
          {(Object.keys(views) as (keyof typeof views)[]).map(key => (
            <button key={key} aria-pressed={view === key} className={view === key ? "active" : ""}
              onClick={() => setView(key)}>{views[key].title}</button>
          ))}
        </div>
        <p>{views[view].hint}</p>
        {!entries.length && <div className="empty-state">{views[view].empty}</div>}
        {entries.map((item, i) => (
          <button key={item.sku_key + i} className="pulse-row" onClick={() => {
            const link = safeHttpUrl(item.link);
            if (view === "bargains" && link) window.open(link, "_blank", "noopener,noreferrer");
            else onSelect(item.vendor, item.sku_key);
          }}>
            <span>{i + 1}</span>
            <strong>{item.sku_label}{item.posted && <small>{formatShortDate(item.posted)}{safeHttpUrl(item.link) && " · 原帖"}</small>}</strong>
            <b className={view === "movers" ? (item.value > 0 ? "status-text-danger" : "status-text-ok") : ""}>
              {view === "hot" ? item.value + " 帖" : formatCny(item.value, true)}
            </b>
            <ArrowUpRight size={14} />
          </button>
        ))}
      </div>
    </section>
  );
}
