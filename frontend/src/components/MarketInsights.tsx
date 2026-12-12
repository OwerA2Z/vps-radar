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
  const [feed, setFeed] = useState<"latest" | "drops" | "changes">("latest");
  const [hours, setHours] = useState(24);
  const [sort, setSort] = useState("heat");
  const [vendor, setVendor] = useState("");
  const [region, setRegion] = useState("");
  const [limit, setLimit] = useState("");
  const [priceType, setPriceType] = useState("premium");
  const [shown, setShown] = useState(20);
  const source = (feed === "changes" ? pulse.changes?.[hours] : pulse[feed]) ?? [];
  const vendors = Array.from(new Set(source.map(row => row.vendor))).sort();
  const regions = Array.from(new Set(source.filter(row => !vendor || row.vendor === vendor)
    .map(row => row.region).filter(Boolean))).sort();
  // 价格过滤严格区分总价与净溢价，缺价不进入限价结果。
  const updates = feed === "changes" ? source.filter(row => sort === "heat" ? !!row.heat :
    (sort === "up" ? (row.value ?? 0) > 0 : (row.value ?? 0) < 0))
    .sort((a, b) => sort === "heat" ? Math.abs(b.heat ?? 0) - Math.abs(a.heat ?? 0)
      : ((b.value ?? 0) - (a.value ?? 0)) * (sort === "up" ? 1 : -1)).slice(0, 10)
    : source.filter(row => (!vendor || row.vendor === vendor) && (!region || row.region === region) &&
      (!limit || (row.total === (priceType === "total") && row.value != null && row.value <= Number(limit))));
  function resetFilters() {
    setVendor(""); setRegion(""); setLimit(""); setShown(20);
  }
  const total = pulse.days.reduce((sum, day) => sum + day.count, 0);
  const peak = Math.max(1, ...pulse.days.map(day => day.count));
  const today = pulse.days[pulse.days.length - 1];
  const entries = pulse[view];
  // 没有交易帖时留一个明确提示，不展示两块空图表。
  if (!total && !pulse.changes?.[168]?.length) return <p className="pulse-empty">近 7 天暂无交易帖</p>;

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
      {pulse.latest && <div className="panel market-feed">
        <div className="quote-head">
          <div className="segmented" role="group" aria-label="挂单动态">
            {([["latest", "新上架"], ["drops", "同帖降价"], ["changes", "行情异动"]] as const).map(([key, label]) =>
              <button key={key} aria-pressed={feed === key} className={feed === key ? "active" : ""}
                onClick={() => { setFeed(key); resetFilters(); }}>{label}</button>)}
          </div>
          {feed === "changes" && <div className="segmented">
            {[24, 168].map(n => <button key={n} aria-pressed={hours === n} className={hours === n ? "active" : ""}
              onClick={() => setHours(n)}>{n === 24 ? "24 小时" : "7 天"}</button>)}
          </div>}
        </div>
        <div className="feed-controls">
          {feed === "changes" ? <div className="segmented">
            {[["heat", "热度变化"], ["up", "涨幅榜"], ["down", "跌幅榜"]].map(([key, name]) =>
              <button key={key} className={sort === key ? "active" : ""} aria-pressed={sort === key}
                onClick={() => setSort(key)}>{name}</button>)}
          </div> : <>
            <select className="select-input" aria-label="商家" value={vendor} onChange={e => {setVendor(e.target.value); setRegion(""); setShown(20);}}>
              <option value="">全部商家</option>{vendors.map(name => <option key={name}>{name}</option>)}
            </select>
            <select className="select-input" aria-label="地区" value={region} onChange={e => {setRegion(e.target.value); setShown(20);}}>
              <option value="">全部地区</option>{regions.map(name => <option key={name}>{name}</option>)}
            </select>
            <select className="select-input" aria-label="价格口径" value={priceType} onChange={e => setPriceType(e.target.value)}>
              <option value="premium">净溢价</option><option value="total">总价</option>
            </select>
            <input className="text-input" type="number" aria-label="价格上限" placeholder="上限 ¥" value={limit}
              onChange={e => {setLimit(e.target.value); setShown(20);}} />
            {(vendor || region || limit) && <button className="btn btn-sm" onClick={resetFilters}>重置</button>}
          </>}
        </div>
        <p>{feed === "changes" ? "对比前一等长时段 · 发帖数与挂单净溢价中位数变化，样本按前期 → 本期展示"
          : "近 7 天在售 · 按发布时间排序 · " + updates.length + " 条" + (source.length >= 200 ? "（仅筛选最新 200 条）" : "")}</p>
        <div className="feed-list" key={[feed,hours,sort,vendor,region,limit,priceType].join("|")}>
          {!updates.length && <div className="empty-state">{feed === "changes" ? "该时段暂无符合条件的异动" :
            feed === "drops" ? "暂未观察到同帖降价" : "暂无新挂单"}</div>}
          {updates.slice(0, shown).map((item, i) => {
            const link = safeHttpUrl(item.link);
            return <button key={i} className="pulse-row" onClick={() => link
              ? window.open(link, "_blank", "noopener,noreferrer") : onSelect(item.vendor, item.sku_key)}>
              <span>{i + 1}</span>
              <strong>{item.sku_label}
                <small>{item.posted ? formatShortDate(item.posted) + " · " + (item.title || "查看挂单")
                  : item.count + " 帖 · " + ((item.heat ?? 0) > 0 ? "+" : "") + item.heat + " 帖"}</small>
                {feed === "changes" && <small>样本 {item.prior_samples} → {item.samples} · {
                  Math.min(item.prior_samples ?? 0, item.samples ?? 0) < 5 ? "样本不足" : "可供参考"}</small>}
                {!!item.cuts && <small>{item.cuts} 次降价 · 累计降 {formatCny(item.saved)} · {formatShortDate(item.last_cut || "")}</small>}
              </strong>
              <b className={item.previous != null || (feed === "changes" && (item.value ?? 0) < 0) ? "status-text-ok" : ""}>
                {feed !== "changes" && (item.total ? "总价 " : "净溢价 ")}{formatCny(item.value, !item.total)}
                {item.previous != null && item.value != null && <small><s>{formatCny(item.previous)}</s> 降 {formatCny(item.previous - item.value)}</small>}
              </b>
              <ArrowUpRight size={14} />
            </button>;
          })}
          {updates.length > shown && <button className="btn btn-sm" onClick={() => setShown(shown + 20)}>查看更多</button>}
        </div>
      </div>}
    </section>
  );
}
