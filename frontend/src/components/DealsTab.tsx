import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { SavePost } from "./SavedPosts";
import { Tags } from "lucide-react";
import { api, formatCny, formatShortDate, queryTradersByCreatorsBatched } from "../api";
import { RISK_LABEL } from "../constants";
import { localPrefs } from "../storage";
import type { WatchlistCapability, CalculatorPrefill, DataMode, Deal, TraderItem } from "../types";
import { safeHttpUrl } from "../utils/sanitize";
import { LoadingRows, EmptyState } from "./PageFeedback";

interface Props {
  mode: DataMode;
  watchCap: WatchlistCapability;
  onNotify: (text:string, error?:boolean) => void;
  onWatch: () => void;
  refreshKey: number;
  onSku: (vendor: string, sku: string) => void;
  onUser: (creator: string) => void;
  onEstimate: (prefill: CalculatorPrefill) => void;
}

const defaults = {vendor:"", region:"", budget:"", days:"", discount:"", hideHigh:false, sort:"discount", visible:20};
// 仅在当前会话按数据域保存浏览位置，不跨用户设备同步。
const positions = new Map<DataMode, {filters: typeof defaults; y:number}>();

export default function DealsTab({watchCap, onNotify, onWatch, mode, refreshKey, onSku, onUser, onEstimate}: Props) {
  const [rows, setRows] = useState<Deal[]>();
  const [scores, setScores] = useState(new Map<string, TraderItem>());
  const [error, setError] = useState("");
  const [retry, setRetry] = useState(0);
  const [saved] = useState(() => history.state?.deals?.[mode] ?? positions.get(mode));
  const [filters, setFilters] = useState<typeof defaults>(() => saved?.filters ?? defaults);
  const {sort, vendor, visible, budget, region, days, discount, hideHigh} = filters;
  const change = (patch: Partial<typeof defaults>) => setFilters(old => ({...old, visible:20, ...patch}));
  const [scoring, setScoring] = useState(true);
  const [watched, setWatched] = useState<Set<string>>();
  const [busy, setBusy] = useState(false);
  const restoreY = useRef(saved?.y ?? 0);
  // 在离开列表之前写入当前历史项，估价页刷新后后退仍能找回浏览位置。
  function remember() {
    try { history.replaceState({...history.state, deals:{[mode]: {filters, y:window.scrollY}}}, ""); }
    catch { /* 内存位置仍可在本次会话使用。 */ }
  }
  const latest = useRef(filters);
  latest.current = filters;
  useLayoutEffect(() => () => {
    positions.set(mode, {filters: latest.current, y: window.scrollY});
  }, [mode]);
  useLayoutEffect(() => {
    if (!rows || (scoring && (sort === "risk" || hideHigh))) return;
    if (restoreY.current) window.scrollTo(0, restoreY.current);
    restoreY.current = 0;
  }, [rows, scoring, sort, hideHigh]);

  useEffect(() => {
    const c = new AbortController();
    setWatched(undefined);
    if (!watchCap.use_server_storage) setWatched(localPrefs.getWatchedSkus());
    else if (watchCap.readable) api.getWatchlist(c.signal).then(res => {
      if (!c.signal.aborted) setWatched(new Set(res.items.filter(i => i.target_type === "sku").map(i => i.target_value)));
    }).catch(() => { if (!c.signal.aborted) setWatched(undefined); });
    return () => c.abort();
  }, [watchCap.use_server_storage, watchCap.readable]);
  async function watch(row: Deal) {
    if (busy || !watched || watched.has(row.sku_key)) return;
    setBusy(true);
    try {
      if (watchCap.use_server_storage) await api.addWatch("sku",row.sku_key,row.sku_label);
      else if (!localPrefs.getWatchedSkus().has(row.sku_key)) localPrefs.toggleWatchedSku(row.sku_key);
      setWatched(new Set(watched).add(row.sku_key));
      onWatch();
      onNotify("已关注 " + row.sku_label);
    } catch { onNotify("关注失败，请重试", true); }
    finally { setBusy(false); }
  }
  useEffect(() => {
    const c = new AbortController();
    setError("");
    setScoring(true);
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
    }).catch(err => { if (!c.signal.aborted) setError(err.message || "挂单加载失败"); })
      .finally(() => { if (!c.signal.aborted) setScoring(false); });
    return () => c.abort();
  }, [mode, refreshKey, retry]);

  const score = (row: Deal) => scores.get(row.is_demo + ":" + row.creator);
  const regions = [...new Set(rows?.filter(r => !vendor || r.vendor === vendor).map(r => r.region).filter(Boolean))].sort();
  const offers = (rows ?? []).filter(r => {
    if ((vendor && r.vendor !== vendor) || (region && r.region !== region)) return false;
    if (budget && (r.ask_price_cny == null || r.ask_price_cny > Number(budget))) return false;
    if (discount && (r.discount == null || r.discount < Number(discount))) return false;
    if (days && (!r.expire_date || !(Date.parse(r.expire_date) - Date.now() >= Number(days)*86400000))) return false;
    return !hideHigh || score(r)?.risk_level !== "high";
  }).sort((a,b) => {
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
      <select className="select-input" aria-label="筛选商家" value={vendor} onChange={e => change({vendor:e.target.value, region:""})}>
        <option value="">全部商家</option>
        {[...new Set(rows?.map(r => r.vendor))].sort().map(name => <option key={name}>{name}</option>)}
      </select>
    </div>
    <div className="segmented" aria-label="挂单排序">
      {[["discount","折价率"],["gap","差价"],["recent","最新发布"],["risk","低风险优先"]].map(([id,label]) =>
        <button key={id} aria-pressed={sort === id} className={sort === id ? "active" : ""}
          onClick={() => change({sort:id})}>{label}</button>)}
    </div>
    <div className="deal-filters">
      <select className="select-input" value={region} aria-label="地区" onChange={e => change({region:e.target.value})}>
        <option value="">全部地区</option>{regions.map(r => <option key={r}>{r}</option>)}
      </select>
      {([["budget","总价上限 ¥"],["discount","最低折价 %"],["days","最少剩余天数"]] as const).map(([key,label]) =>
        <input key={key} type="number" min={0} className="text-input" aria-label={label} placeholder={label}
          value={filters[key]} onChange={e => change({[key]:e.target.value})} />)}
      <label><input type="checkbox" checked={hideHigh} onChange={e => change({hideHigh:e.target.checked})}/> 隐藏高风险</label>
      <button className="btn btn-sm" onClick={() => setFilters(defaults)}>重置</button>
    </div>
    <p>近 30 天在售 · 比近 90 天同款净溢价中位数低至少 ¥10，正中位数另需折价 ≥ 10%。至少 3 位其他卖家。
      {hideHigh && "未评分仍显示。"}{sort === "risk" && "未评分排在最后。"}</p>
    {error ? <button className="btn" onClick={() => setRetry(retry+1)}>{error} · 重试</button> :
      !rows || (scoring && (hideHigh || sort === "risk")) ? <LoadingRows /> : !offers.length ? <EmptyState>暂未找到低于同款中位数且样本充足的在售挂单。</EmptyState> :
      offers.slice(0,visible).map(row => {
        const risk = score(row);
        const age = Date.now() - Date.parse(row.updated);
        const fresh = age >= 7*86400000 ? "7 天未更新" : Date.parse(row.updated) > Date.parse(row.pub_date)
          ? (age < 86400000 ? "近期改价" : "") : age < 3600000 ? "刚刚发布" :
            new Date(row.pub_date).toDateString() === new Date().toDateString() ? "今日新增" : "";
        const ratio = row.discount;
        const level = (ratio == null ? row.gap >= 80 : ratio >= 35) ? "超值" :
          (ratio == null ? row.gap >= 30 : ratio >= 20) ? "值得关注" : "略低于行情";
        const link = safeHttpUrl(row.link);
        return <article key={row.post_id} className="deal-row" onClickCapture={remember}>
          <div>
            <button className="link-btn" onClick={() => onSku(row.vendor,row.sku_key)}>{row.sku_label}</button>
            {!!row.is_demo && <span className="badge badge-neutral">演示</span>}
            <small>{formatShortDate(row.pub_date)} · {row.region || row.vendor} {fresh}</small>
            <div className="deal-title">{row.title}</div>
          </div>
          <div><small>净溢价 / 中位数</small><b>{formatCny(row.net_premium_cny,true)}</b> / {formatCny(row.median,true)}
            <small>总价 {formatCny(row.ask_price_cny)} · {row.expire_date ? "余 " + Math.ceil((Date.parse(row.expire_date)-Date.now())/86400000) + " 天" : "到期未知"}</small></div>
          <div><small>{level} · 低于同款</small><strong className="status-text-ok">{formatCny(row.gap)}</strong>
            <small>{row.discount == null ? "非正基准，不计比例" : "折价 " + row.discount + "%"}</small></div>
          <div><button className="link-btn" onClick={() => onUser(row.creator)}>{row.creator}</button>
            <small>{risk ? RISK_LABEL[risk.risk_level] : "暂无评分"}</small></div>
          <div className="deal-actions">
            <SavePost row={{...row, ask_price_cny:row.ask_price_cny ?? null, price_mode:row.price_mode || "unknown"}}/>
            {watched && (!watchCap.use_server_storage || watchCap.can_create || watched.has(row.sku_key)) &&
              <button className="btn btn-sm" disabled={busy || watched.has(row.sku_key)} onClick={() => void watch(row)}>
                {watched.has(row.sku_key) ? "已关注" : "关注"}</button>}
            <button className="btn btn-sm" onClick={() => onEstimate(row)}>估价</button>
            {link && <a className="btn btn-sm btn-primary" target="_blank" rel="noopener noreferrer" href={link}>原帖 ↗</a>}
          </div>
        </article>;
      })}
    {offers.length > visible && <button className="btn" onClick={() => change({visible:visible+20})}>查看更多</button>}
  </section>;
}
