import { useEffect, useState } from "react";
import { Tags } from "lucide-react";
import { api, formatCny, formatShortDate, queryTradersByCreatorsBatched } from "../api";
import { RISK_LABEL } from "../constants";
import type { CalculatorPrefill, DataMode, Deal, TraderItem } from "../types";
import { safeHttpUrl } from "../utils/sanitize";
import { LoadingRows, EmptyState } from "./PageFeedback";

interface Props {
  mode: DataMode;
  refreshKey: number;
  onSku: (vendor: string, sku: string) => void;
  onUser: (creator: string) => void;
  onEstimate: (prefill: CalculatorPrefill) => void;
}

export default function DealsTab({mode, refreshKey, onSku, onUser, onEstimate}: Props) {
  const [rows, setRows] = useState<Deal[]>();
  const [scores, setScores] = useState(new Map<string, TraderItem>());
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [sort, setSort] = useState("discount");
  const [vendor, setVendor] = useState("");
  const [visible, setVisible] = useState(20);
  useEffect(() => {
    const c = new AbortController();
    setError("");
    setRows(undefined);
    setScores(new Map());
    api.getOffers(mode, c.signal).then(async ({items}) => {
      if (c.signal.aborted) return;
      setRows(items);
      // 评分沿用交易者接口的访问权限，不将无评分视为低风险，也不跨演示域合并同名账号。
      await Promise.all(([0, 1] as const).map(async demo => {
        const creators = [...new Set(items.filter(r => r.is_demo === demo).map(r => r.creator))];
        if (!creators.length) return;
        const result = await queryTradersByCreatorsBatched({mode: demo ? "demo" : "real", creators}, c.signal);
        if (c.signal.aborted) return;
        setScores(old => {
          const next = new Map(old);
          for (const item of result.items) next.set(demo + ":" + item.creator, item);
          return next;
        });
      })).catch(() => { /* 评分不可用时仍展示挂单。 */ });
    }).catch(err => { if (!c.signal.aborted) setError(err.message || "挂单加载失败"); });
    return () => c.abort();
  }, [mode, refreshKey, retry]);

  const score = (row: Deal) => scores.get(row.is_demo + ":" + row.creator);
  const offers = (rows ?? []).filter(r => !vendor || r.vendor === vendor).sort((a,b) => {
    if (sort === "recent") return b.timestamp - a.timestamp;
    if (sort === "risk") return (score(a)?.score ?? Infinity) - (score(b)?.score ?? Infinity) || b.timestamp - a.timestamp;
    if (sort === "gap") return b.gap - a.gap;
    return (b.discount ?? -Infinity) - (a.discount ?? -Infinity) || b.gap - a.gap;
  });
  return <section className="panel deals">
    <div className="panel-header">
      <h2 className="panel-title"><Tags size={17} />捡漏中心
        {rows && <span className="badge badge-neutral">{offers.length} 条在售</span>}
      </h2>
      <select className="select-input" aria-label="筛选商家" value={vendor} onChange={e => {setVendor(e.target.value); setVisible(20);}}>
        <option value="">全部商家</option>
        {[...new Set(rows?.map(r => r.vendor))].sort().map(name => <option key={name}>{name}</option>)}
      </select>
    </div>
    <div className="segmented" aria-label="挂单排序">
      {[["discount","折价率"],["gap","差价"],["recent","最新发布"],["risk","低风险优先"]].map(([id,label]) =>
        <button key={id} aria-pressed={sort === id} className={sort === id ? "active" : ""}
          onClick={() => {setSort(id); setVisible(20);}}>{label}</button>)}
    </div>
    <p>近 30 天在售 · 净溢价低于近 90 天同款中位数，排除卖家本人，至少 3 位其他卖家。{sort === "risk" && "未评分排在最后。"}</p>
    {error ? <button className="btn" onClick={() => setRetry(retry+1)}>{error} · 重试</button> :
      !rows ? <LoadingRows /> : !offers.length ? <EmptyState>暂未找到低于同款中位数且样本充足的在售挂单。</EmptyState> :
      offers.slice(0,visible).map(row => {
        const risk = score(row);
        const link = safeHttpUrl(row.link);
        return <article key={row.post_id} className="deal-row">
          <div>
            <button className="link-btn" onClick={() => onSku(row.vendor,row.sku_key)}>{row.sku_label}</button>
            {!!row.is_demo && <span className="badge badge-neutral">演示</span>}
            <small>{formatShortDate(row.pub_date)} · {row.region || row.vendor}</small>
            <div className="deal-title">{row.title}</div>
          </div>
          <div><small>净溢价 / 中位数</small><b>{formatCny(row.net_premium_cny,true)}</b> / {formatCny(row.median,true)}
            <small>{row.count} 位卖家参考</small></div>
          <div><small>低于同款</small><strong className="status-text-ok">{formatCny(row.gap)}</strong>
            <small>{row.discount == null ? "非正基准，不计比例" : "折价 " + row.discount + "%"}</small></div>
          <div><button className="link-btn" onClick={() => onUser(row.creator)}>{row.creator}</button>
            <small>{risk ? RISK_LABEL[risk.risk_level] : "暂无评分"}</small></div>
          <div className="deal-actions">
            <button className="btn btn-sm" onClick={() => onEstimate(row)}>估价</button>
            {link && <a className="btn btn-sm btn-primary" target="_blank" rel="noopener noreferrer" href={link}>原帖 ↗</a>}
          </div>
        </article>;
      })}
    {offers.length > visible && <button className="btn" onClick={() => setVisible(visible+20)}>查看更多</button>}
  </section>;
}
